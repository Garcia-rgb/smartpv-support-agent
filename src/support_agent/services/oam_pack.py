"""SmartLogger E (iCleanLogger) OAM backup package parser, updater, and verifier.

Processes user-supplied OAM backup archives (`*.tar.gz`), Southbound device plans
(Excel/CSV/OCR/text/LLM-extracted JSON), Southbound vendor Modbus model workbooks
(`*.xlsx`), and optional Northbound dispatch point tables (`*.xlsx`/`*.csv`), then
outputs a verified restore-ready `OAM_backup_*.tar.gz` package while preserving all
certificates, identity settings, and unrelated archive files.
"""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import re
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any

from .oam_models import (
    _WRITE_PATTERNS,
    NORTH_METRIC_ALIASES,
    SouthModel,
    compile_south_model,
    norm_signal,
    read_xlsx_sheets,
)

MAX_OAM_TAR_BYTES = 25 * 1024 * 1024
MAX_UNCOMPRESSED_TAR_BYTES = 120 * 1024 * 1024
MAX_TAR_MEMBERS = 1200

IOA_BASE: dict[str, int] = {"遥信": 1, "遥测": 16385, "遥控": 24577, "遥调": 25089}
IOA_END: dict[str, int] = {"遥信": 16385, "遥测": 24577, "遥控": 25089, "遥调": 28673}
NORTH_CHANNELS: dict[str, str] = {"sub": "sgcc.yaml", "trd": "sgcc_trd.yaml"}
SYNTHETIC_BASE: dict[str, tuple[str, int]] = {"遥测": ("YC", 64900), "遥信": ("YX", 64800)}

ALLOWED_CERT_SYMLINKS = {
    "/oam/OAM/.pinnet_cert_requests/sub",
    "/oam/OAM/.pinnet_cert_requests/trd",
}

YX_SITE_LOCAL: dict[str, int] = {
    "遥调控制软压板状态": 64002,
    "AGC运行状态": 64064,
    "AGC投退状态": 64001,
    "AGC控制方式": 64002,
    "AGC增闭锁状态": 64003,
    "AGC减闭锁状态": 64004,
    "AVC运行状态": 64065,
    "AVC投退状态": 64005,
    "AVC控制方式": 64006,
    "AVC指令类别": 64066,
    "AVC增闭锁状态": 64007,
    "AVC减闭锁状态": 64008,
}

FIXED_LOCAL_MAP: dict[str, dict[str, int]] = {
    "遥信": YX_SITE_LOCAL,
    "遥测": {
        "全站额定装机容量": 64114,
        "有功目标指令返回值": 64117,
        "有功目标返回值": 64117,
        "有功调节设定值反馈": 64117,
        "系统可增无功": 64123,
        "系统可减无功": 64124,
        "电压目标返回值": 64121,
        "电压目标指令返回值": 64121,
        "无功目标返回值": 64122,
        "无功目标指令返回值": 64122,
    },
    "遥控": {
        "AGC投退": 64501,
        "AVC投退": 64503,
        "AVC电压模式投退": 64515,
        "AVC无功模式投退": 64514,
    },
    "遥调": {
        "有功功率控制指令#PLC": 64605,
        "有功功率控制指令": 64605,
        "有功目标指令值": 64605,
        "无功目标指令值": 64615,
        "无功功率控制指令": 64615,
        "电压目标指令值": 64606,
        "电压控制指令": 64606,
    },
}

DEFAULT_STANDARD_YC_METRICS: list[tuple[str, str, str, str]] = [
    ("ua", "A相电压", "kV", "0.001"),
    ("ub", "B相电压", "kV", "0.001"),
    ("uc", "C相电压", "kV", "0.001"),
    ("ia", "A相电流", "A", "0.1"),
    ("ib", "B相电流", "A", "0.1"),
    ("ic", "C相电流", "A", "0.1"),
    ("p", "有功功率", "kW", "0.00001"),
    ("q", "无功功率", "kVar", "0.00001"),
    ("e_day", "日发电量", "kWh", "0.001"),
    ("e_total", "总发电量", "kWh", "0.001"),
]


@dataclass
class PlannedDevice:
    order: int
    name: str
    address: int
    esn: str = ""
    esn_assumed: bool = False
    address_assumed: bool = False
    power_kw: float | None = None
    model_hint: str = ""
    com_port: int | None = None
    baudrate: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlannedDevice:
        return cls(
            order=int(data["order"]),
            name=str(data["name"]),
            address=int(data["address"]),
            esn=str(data.get("esn") or ""),
            esn_assumed=bool(data.get("esn_assumed", False)),
            address_assumed=bool(data.get("address_assumed", False)),
            power_kw=float(data["power_kw"]) if data.get("power_kw") is not None else None,
            model_hint=str(data.get("model_hint") or ""),
            com_port=int(data["com_port"]) if data.get("com_port") is not None else None,
            baudrate=int(data["baudrate"]) if data.get("baudrate") is not None else None,
        )


@dataclass
class AlgoOptions:
    update_algo: bool = False
    apparent_power_ratio: str = "1.1"
    power_factor: str = "0.8"
    minimal_params: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> AlgoOptions:
        if not data:
            return cls()
        return cls(
            update_algo=bool(data.get("update_algo", False)),
            apparent_power_ratio=str(data.get("apparent_power_ratio") or "1.1"),
            power_factor=str(data.get("power_factor") or "0.8"),
            minimal_params=bool(data.get("minimal_params", True)),
        )


@dataclass
class DevicePlan:
    devices: list[PlannedDevice]
    algo: AlgoOptions = field(default_factory=AlgoOptions)
    expand_north_to_devices: bool = False
    notes: list[str] = field(default_factory=list)
    llm_model_location: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "devices": [d.to_dict() for d in self.devices],
            "algo": self.algo.to_dict(),
            "expand_north_to_devices": self.expand_north_to_devices,
            "notes": list(self.notes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DevicePlan:
        return cls(
            devices=[PlannedDevice.from_dict(d) for d in (data.get("devices") or [])],
            algo=AlgoOptions.from_dict(data.get("algo")),
            expand_north_to_devices=bool(data.get("expand_north_to_devices", False)),
            notes=list(data.get("notes") or []),
        )


@dataclass(frozen=True)
class BuildOamResult:
    filename: str
    tar_bytes: bytes
    reply_markdown: str
    summary: dict[str, Any]
    plan: DevicePlan
    delivery_type: str = "oam_formal"
    blocked: bool = False
    unmatched_details: list[dict[str, Any]] = field(default_factory=list)
    unmatched_signature: str = ""


def unmatched_signature(unmatched_details: list[dict[str, Any]]) -> str:
    """Compute a stable signature over unmatched point items for debug-pack confirmation."""
    canonical = sorted(
        (
            str(item.get("channel") or ""),
            str(item.get("ioa") or ""),
            str(item.get("signal_name") or ""),
            str(item.get("point_type") or ""),
        )
        for item in unmatched_details
    )
    raw_json = json.dumps(canonical, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw_json).hexdigest()[:16]


def inspect_oam_backup(base_backup_bytes: bytes) -> dict[str, Any]:
    """Safely inspect target identity, version, south count, and channels of an OAM .tar.gz."""
    backup_sha256 = hashlib.sha256(base_backup_bytes).hexdigest()
    with tarfile.open(fileobj=io.BytesIO(base_backup_bytes), mode="r:gz") as base_tar:
        tar_idx = index_oam_tar(base_tar)
        logger_xml = _read_tar_member(base_tar, tar_idx, "device/logger_device.xml")
        south_xml = _read_tar_member(base_tar, tar_idx, "device/south_device.xml")
        if not logger_xml or not south_xml:
            raise ValueError("底包缺少 device/logger_device.xml 或 device/south_device.xml")
        logger_root = ET.fromstring(logger_xml)
        logger_esn = (logger_root.findtext(".//ESN") or "").strip()
        if not logger_esn:
            raise ValueError("底包 logger_device.xml 缺少数采器 ESN")
        busi_name = (logger_root.findtext(".//BusiName") or "").strip()
        south_tags = ET.fromstring(south_xml).findall("Tag")
        north_channels = [
            ch for ch, fname in NORTH_CHANNELS.items() if f"backup/{fname}" in tar_idx
        ]
        m_ver = re.search(r"created by version:\s*([^\s>]+)", _decode_text(logger_xml))
        return {
            "backup_sha256": backup_sha256,
            "logger_esn": logger_esn,
            "busi_name": busi_name,
            "version": m_ver.group(1) if m_ver else "",
            "south_count": len(south_tags),
            "north_channels": north_channels,
            "has_algo": "backup/algo_yaml/XN.yaml" in tar_idx,
        }


# ---------------------------------------------------------------------------
# Tar.gz archive indexing, safety validation & read-back verification
# ---------------------------------------------------------------------------


def index_oam_tar(archive: tarfile.TarFile) -> dict[str, tarfile.TarInfo]:
    """Validate and index all members of an OAM backup .tar.gz archive."""
    index: dict[str, tarfile.TarInfo] = {}
    links: set[PurePosixPath] = set()
    total_bytes = 0
    members = archive.getmembers()
    if len(members) > MAX_TAR_MEMBERS:
        raise ValueError(f"备份包条目数超过安全上限 ({MAX_TAR_MEMBERS})")

    for member in members:
        if "\\" in member.name:
            raise ValueError(f"备份包包含非法反斜杠路径：{member.name}")
        path = PurePosixPath(member.name)
        if not path.parts or path.parts[0] != "backup" or ".." in path.parts:
            raise ValueError(f"备份包包含不支持的路径：{member.name}")
        allowed_link = (
            member.issym()
            and path.parts[:2] == ("backup", "cert")
            and path.name == "cert_requests"
            and member.linkname in ALLOWED_CERT_SYMLINKS
        )
        if not (member.isdir() or member.isfile() or allowed_link):
            raise ValueError(f"备份包包含不受支持的条目类型：{member.name}")
        norm_name = str(path)
        if norm_name in index:
            raise ValueError(f"备份包路径重复：{norm_name}")
        if member.isfile():
            total_bytes += int(member.size)
            if total_bytes > MAX_UNCOMPRESSED_TAR_BYTES:
                raise ValueError("备份包解压体积超过安全上限")
        index[norm_name] = member
        if allowed_link:
            links.add(path)

    for norm_name in index:
        p = PurePosixPath(norm_name)
        if any(parent in links for parent in p.parents):
            raise ValueError(f"备份包包含位于证书链接下的非法条目：{norm_name}")

    return index


def _read_tar_member(
    archive: tarfile.TarFile, index: dict[str, tarfile.TarInfo], rel_path: str
) -> bytes | None:
    key = rel_path if rel_path.startswith("backup/") else f"backup/{rel_path}"
    member = index.get(key)
    if member is None or not member.isfile():
        return None
    handle = archive.extractfile(member)
    return handle.read() if handle is not None else None


def _repack_single_file_targz(
    existing_payload: bytes | None, inner_filename: str, content: bytes
) -> bytes:
    out = io.BytesIO()
    base_member: tarfile.TarInfo | None = None
    if existing_payload:
        try:
            with tarfile.open(fileobj=io.BytesIO(existing_payload), mode="r:gz") as old_tar:
                members = old_tar.getmembers()
                if len(members) == 1 and members[0].isfile() and "/" not in members[0].name:
                    base_member = copy.copy(members[0])
        except tarfile.TarError:
            base_member = None
    with tarfile.open(fileobj=out, mode="w:gz") as new_tar:
        if base_member is not None:
            member = base_member
            member.name = inner_filename
            member.pax_headers = {k: v for k, v in member.pax_headers.items() if k != "size"}
            member.size = len(content)
        else:
            member = tarfile.TarInfo(inner_filename)
            member.mode = 0o777
            member.size = len(content)
        new_tar.addfile(member, io.BytesIO(content))
    return out.getvalue()


def write_and_verify_oam_tar(base_bytes: bytes, changes: dict[str, bytes]) -> bytes:
    """Apply `changes` onto `base_bytes`, write a new .tar.gz in memory, and verify read-back."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(base_bytes), mode="r:gz") as base_tar:
        base_index = index_oam_tar(base_tar)
        merged_index: dict[str, tarfile.TarInfo] = dict(base_index)

        # Ensure parent directories and TarInfo entries exist for any newly added files.
        for path in changes:
            parts = PurePosixPath(path).parts
            for depth in range(1, len(parts)):
                parent = str(PurePosixPath(*parts[:depth]))
                if parent not in merged_index:
                    d_info = tarfile.TarInfo(parent)
                    d_info.type = tarfile.DIRTYPE
                    d_info.mode = 0o777
                    merged_index[parent] = d_info
            if path not in merged_index:
                f_info = tarfile.TarInfo(path)
                f_info.mode = 0o777
                merged_index[path] = f_info

        with tarfile.open(fileobj=buf, mode="w:gz") as out_tar:
            for name, member in merged_index.items():
                if name in changes:
                    m_copy = copy.copy(member)
                    m_copy.pax_headers = {
                        k: v for k, v in m_copy.pax_headers.items() if k != "size"
                    }
                    m_copy.size = len(changes[name])
                    out_tar.addfile(m_copy, io.BytesIO(changes[name]))
                elif member.isfile() and name in base_index:
                    stream = base_tar.extractfile(member)
                    if stream is None:
                        raise ValueError(f"无法读取原包成员 {name}")
                    with stream:
                        out_tar.addfile(member, stream)
                else:
                    out_tar.addfile(member)

        result_bytes = buf.getvalue()
        # Full read-back verification against original untouched entries + new entries.
        with tarfile.open(fileobj=io.BytesIO(result_bytes), mode="r:gz") as verify_tar:
            actual = index_oam_tar(verify_tar)
            if list(merged_index) != list(actual):
                raise ValueError("新包成员清单回读校验失败")
            for name, expected_member in merged_index.items():
                got_member = actual[name]
                if (got_member.type, got_member.mode, got_member.linkname) != (
                    expected_member.type,
                    expected_member.mode,
                    expected_member.linkname,
                ):
                    raise ValueError(f"新包文件属性校验失败：{name}")
                if got_member.isfile():
                    expected_data = (
                        changes[name]
                        if name in changes
                        else base_tar.extractfile(base_index[name]).read()
                    )
                    got_data = verify_tar.extractfile(got_member).read()
                    if got_data != expected_data:
                        raise ValueError(f"新包内容校验失败：{name}")
        return result_bytes


# ---------------------------------------------------------------------------
# Attachment classification & CSV/Excel parsing
# ---------------------------------------------------------------------------


def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def classify_pack_attachment(filename: str, data: bytes) -> str:
    """Classify an uploaded non-image attachment for OAM backup configuration."""
    lower = (filename or "").lower()
    if lower.endswith((".tar.gz", ".tgz")):
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
                idx = index_oam_tar(tf)
        except (tarfile.TarError, EOFError, OSError) as exc:
            raise ValueError(f"{filename} 不是有效的 OAM 配置备份包（.tar.gz）：{exc}") from exc
        if "backup/STRUCTURE_ONLY.txt" in idx:
            raise ValueError(
                f"{filename} 是空包结构模板，请上传实际导出的 OAM_backup_*.tar.gz 配置备份包"
            )
        has_logger = "backup/device/logger_device.xml" in idx
        has_south = "backup/device/south_device.xml" in idx
        if not has_logger or not has_south:
            raise ValueError(
                f"{filename} 缺少 logger_device.xml 或 south_device.xml，请确认是否为数采E备份包"
            )
        return "oam_backup"

    if lower.endswith(".xlsx"):
        sheets = read_xlsx_sheets(data)
        from .oam_models import is_south_model_sheets

        if is_south_model_sheets(sheets):
            return "south_model"

        sheet_names = [norm_signal(s) for s, _ in sheets]
        has_south_sheet = any("南向设备" in s for s in sheet_names)
        has_north_sheet = any(_is_north_sheet(s, rows) for s, rows in sheets)
        if has_south_sheet and has_north_sheet:
            return "combined_workbook"
        if has_north_sheet:
            return "north_table"
        if has_south_sheet or any(_parse_device_rows_from_table(rows) for _, rows in sheets):
            return "device_table"
        return "generic_table"

    if lower.endswith(".csv"):
        text = _decode_text(data)
        rows = list(csv.reader(io.StringIO(text)))
        if rows:
            first_joined = ",".join(norm_signal(c) for c in rows[0])
            if any(k in first_joined for k in ("104地址", "信息体地址", "点号")) and (
                "信号名称" in first_joined or "点名" in first_joined
            ):
                return "north_table"
        if _parse_device_rows_from_table(_read_csv_rows(data)):
            return "device_table"
        return "generic_table"

    raise ValueError(f"不支持的文件格式：{filename}")


def _north_kind_aliases(kind: str) -> set[str]:
    return {kind, f"{kind}表", f"{kind}点表", f"北向{kind}", f"{kind}数据表", f"{kind}数据点表"}


def _is_north_sheet(sheet_name: str, rows: list[tuple[int, dict[str, str]]]) -> bool:
    sname = norm_signal(sheet_name)
    if any(sname in _north_kind_aliases(kind) for kind in IOA_BASE):
        return True
    for _, vals in rows[:6]:
        hdrs = {norm_signal(v) for v in vals.values()}
        has_sig = any("信号名称" in h or h == "点名" or h == "名称" for h in hdrs)
        has_ioa = any(
            k in h
            for h in hdrs
            for k in ("点号", "104地址", "信息体地址", "IOA", "地址")
        )
        if has_sig and has_ioa and not any("设备名称" in h or "设备型号" in h for h in hdrs):
            return True
    return False


# ---------------------------------------------------------------------------
# Numeric, formatting, and XML/YAML helpers
# ---------------------------------------------------------------------------


def _fmt_decimal_str(val: Decimal) -> str:
    normed = val.normalize()
    text = format(normed, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _parse_int(value: Any, label: str, low: int = 0, high: int = 0xFFFFFF) -> int:
    s = str(value).strip()
    if re.fullmatch(r"(?i)0x[\da-f]+", s):
        parsed = int(s, 16)
    else:
        num = Decimal(s)
        if not num.is_finite() or num != num.to_integral_value():
            raise ValueError(f"{label} 应为整数：{value}")
        parsed = int(num)
    if not (low <= parsed <= high):
        raise ValueError(f"{label} 超出范围 {low}–{high}：{parsed}")
    return parsed


def _parse_decimal(value: Any, default: str = "0") -> Decimal:
    s = str(value or "").strip() or default
    res = Decimal(s)
    if not res.is_finite() or abs(res) > Decimal("1e12"):
        raise ValueError(f"数值超出合理范围：{value}")
    return res


def _xml_bytes(root: ET.Element) -> bytes:
    ET.indent(root, space="    ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


# ---------------------------------------------------------------------------
# Device extraction (Excel / CSV / OCR / Prompt / DeepSeek or Qwen JSON)
# ---------------------------------------------------------------------------

DEVICE_EXTRACTION_SYSTEM_PROMPT = (
    "你是光伏数采E（iCleanLogger）南向设备清单提取器。"
    "根据用户描述、图片OCR文字或表格内容，提取逆变器/从站设备的有序清单与群调群控参数。"
    "如果原文只写了型号和数量（如 SG20RT 1台、SG100CX 6台），按顺序展开成逐台列表；"
    "如果某字段未提供（例如名称、通讯地址、SN），留空或填 null，不要编造实际 SN；"
    "如果提到了型号（如 SG20RT、SG110CX、SUN2000-100KTL），"
    "从型号提取额定功率 kW（如 20、110、100）。"
    "只返回严格 JSON 对象：\n"
    '{"target_count": 15, "expand_north_to_devices": true, "update_algo": true, '
    '"apparent_power_ratio": "1.1", "power_factor": "0.8", '
    '"devices": [{"name": "NB01", "address": 1, "esn": null, "power_kw": 20, "model": "SG20RT"}]}'
)


def infer_power_kw_from_model(model_hint: str) -> float | None:
    """Infer inverter rated active power (kW) from common PV inverter model names."""
    text = norm_signal(model_hint).upper()
    if not text:
        return None
    # Avoid matching range family names like "SG100-150K" or "SG33-110K"
    if re.search(r"(?:SG|JDZGL)\d+-\d+K", text):
        return None
    patterns = (
        r"SUN2000-(\d{2,3})KTL",
        r"SUN2000-(\d{2,3})K",
        r"SG(\d{2,3})(?:RT|CX|HX|KTL|K)(?:-|$|[A-Z0-9])",
        r"GW(\d{2,3})K",
        r"GCI-(\d{2,3})K",
        r"(\d{2,3})\s*(?:KW|KVA)",
    )
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            val = float(m.group(1))
            if 1 <= val <= 5000:
                return val
    return None


def _read_csv_rows(data: bytes) -> list[tuple[int, dict[str, str]]]:
    text = _decode_text(data)
    reader = csv.reader(io.StringIO(text))
    rows: list[tuple[int, dict[str, str]]] = []
    for idx, line in enumerate(reader, 1):
        vals: dict[str, str] = {}
        for col_idx, cell in enumerate(line):
            cleaned = cell.strip()
            if cleaned:
                vals[_col_letter(col_idx)] = cleaned
        if vals:
            rows.append((idx, vals))
    return rows


def _col_letter(zero_based: int) -> str:
    n = zero_based + 1
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _find_header_row(
    rows: list[tuple[int, dict[str, str]]], required_any: tuple[str, ...]
) -> tuple[int, dict[str, str]] | None:
    for line_no, vals in rows[:8]:
        norm_vals = {col: norm_signal(v) for col, v in vals.items()}
        if any(req in h for h in norm_vals.values() for req in required_any):
            return line_no, norm_vals
    return None


def _parse_device_rows_from_table(
    rows: list[tuple[int, dict[str, str]]],
) -> list[dict[str, Any]]:
    hdr_info = _find_header_row(
        rows, ("设备名称", "设备型号", "规格型号", "通讯地址", "Modbus地址", "型号", "名称")
    )
    if hdr_info is None:
        return []
    hdr_line, headers = hdr_info
    col_to_field: dict[str, str] = {}
    for col, title in headers.items():
        t = title.casefold()
        has_name = any(k in t for k in ("设备名称", "逆变器名称", "业务名称", "名称"))
        has_addr = any(
            k in t for k in ("通讯地址", "modbus地址", "modbus设备地址", "从站地址", "设备地址")
        )
        has_model = any(
            k in t for k in ("华为模型", "设备型号", "规格型号", "逆变器型号", "点表型号", "型号")
        )
        if any(k in t for k in ("主站序号", "序号")) and "order" not in col_to_field.values():
            col_to_field[col] = "order"
        elif has_name and "name" not in col_to_field.values():
            col_to_field[col] = "name"
        elif has_addr or t == "地址":
            col_to_field[col] = "address"
        elif any(k in t for k in ("额定功率", "装机容量", "容量", "功率")):
            col_to_field[col] = "power_kw"
        elif any(k in t for k in ("数量", "台数")):
            col_to_field[col] = "count"
        elif has_model:
            col_to_field[col] = "model"
        elif t in {"esn", "sn", "序列号", "设备sn", "设备esn"} or "sn" in t:
            col_to_field[col] = "esn"
        elif "串口" in t or t == "com":
            col_to_field[col] = "com_port"
        elif "波特率" in t:
            col_to_field[col] = "baudrate"

    parsed: list[dict[str, Any]] = []
    for _, vals in rows:
        if _ <= hdr_line:
            continue
        item: dict[str, Any] = {}
        for col, field_name in col_to_field.items():
            if col in vals and vals[col]:
                item[field_name] = vals[col].strip()
        if not item:
            continue
        # Handle contract/summary tables that have `型号` + `数量`
        count = 1
        if "count" in item and not item.get("name"):
            m_cnt = re.search(r"\d+", str(item["count"]))
            if m_cnt:
                count = max(1, min(100, int(m_cnt.group(0))))
        if item.get("name") or item.get("model") or item.get("power_kw") or item.get("address"):
            for _k in range(count):
                row_copy = dict(item)
                row_copy.pop("count", None)
                parsed.append(row_copy)
    return parsed


def _parse_multiline_ocr_table(lines: list[str]) -> list[dict[str, Any]]:
    """Parse vertical cell-per-line OCR output when device rows contain NB names."""
    dev_indices = [
        i
        for i, ln in enumerate(lines)
        if re.fullmatch(r"(?i)\d*NB\d+", ln)
    ]
    if not dev_indices:
        return []
    header_lines = [norm_signal(ln).upper() for ln in lines[: dev_indices[0]]]
    has_esn_col = any("ESN" in h or "SN" in h for h in header_lines)
    addr_first = True
    addr_idx = next((i for i, h in enumerate(header_lines) if "地址" in h), -1)
    pwr_idx = next(
        (i for i, h in enumerate(header_lines) if "功率" in h or "容量" in h), -1
    )
    if addr_idx >= 0 and pwr_idx >= 0:
        addr_first = addr_idx < pwr_idx

    model_re = re.compile(
        r"(?i)(?<![A-Za-z0-9])"
        r"((?:SUN2000[S_-]*\d+(?:\.\d+)?|SG\d+(?:-\d+)?[A-Z0-9-]*|JDZGL[A-Z0-9_-]*))"
    )
    devices: list[dict[str, Any]] = []
    for pos, start_i in enumerate(dev_indices):
        end_i = dev_indices[pos + 1] if pos + 1 < len(dev_indices) else len(lines)
        # Do not consume the sequential row index belonging to the next device row
        if (
            pos + 1 < len(dev_indices)
            and end_i - 1 > start_i
            and lines[end_i - 1].isdigit()
            and int(lines[end_i - 1]) == pos + 2
        ):
            end_i -= 1
        fields = lines[start_i + 1 : end_i]
        model_val = ""
        esn_val = ""
        nums: list[float] = []
        extra_tokens: list[str] = []
        for fld in fields:
            m_mod = model_re.search(fld)
            if m_mod and not model_val:
                model_val = m_mod.group(1)
                tail = (fld[: m_mod.start()] + " " + fld[m_mod.end() :]).strip()
                if tail:
                    extra_tokens.append(tail)
                continue
            if re.fullmatch(r"\d+(?:\.\d+)?", fld):
                nums.append(float(fld))
            else:
                extra_tokens.append(fld)

        addr_val: int | None = None
        kw_val: float | None = None
        if len(nums) >= 2:
            first, second = nums[0], nums[1]
            if addr_first:
                if 1 <= first <= 247:
                    addr_val = int(first)
                kw_val = second
            else:
                kw_val = first
                if 1 <= second <= 247:
                    addr_val = int(second)
            if len(nums) >= 3 and has_esn_col and not extra_tokens:
                extra_tokens.append(str(int(nums[2]) if nums[2].is_integer() else nums[2]))
        elif len(nums) == 1:
            v = nums[0]
            if pwr_idx >= 0 and addr_idx < 0:
                kw_val = v
            elif 1 <= v <= 247 and addr_first:
                addr_val = int(v)
            else:
                kw_val = v

        if extra_tokens:
            esn_val = extra_tokens[-1].strip()
        devices.append(
            {
                "order": pos + 1,
                "name": lines[start_i].strip(),
                "address": addr_val,
                "power_kw": kw_val,
                "model": model_val,
                "esn": esn_val or None,
            }
        )
    return devices


def _extract_brand_or_model_hint(text: str) -> str:
    """Extract an explicit inverter model code or normalized vendor brand from text."""
    normed = unicodedata_normalize(text)
    m_mod = re.search(
        r"(?i)(?<![A-Za-z0-9])((?:SG|SUN2000|JDZGL|GW|GCI)[A-Z0-9._-]{2,24})(?![A-Za-z0-9])",
        normed,
    )
    if m_mod:
        return m_mod.group(1)
    m_brand = re.search(
        r"(阳光|阳关|Sungrow|华为|Huawei|固德威|GoodWe|锦浪|Ginlong|古瑞瓦特|上能)",
        normed,
        re.I,
    )
    if not m_brand:
        return ""
    b = m_brand.group(1)
    low = b.casefold()
    if b in {"阳光", "阳关"} or low == "sungrow":
        return "阳光"
    if b == "华为" or low == "huawei":
        return "华为"
    if b == "固德威" or low == "goodwe":
        return "固德威"
    if b == "锦浪" or low == "ginlong":
        return "锦浪"
    return b


def _parse_text_and_ocr_devices(combined_text: str) -> list[dict[str, Any]]:
    """Deterministic extractor for device tables, ranges, and quantity rows in text/OCR."""
    text = unicodedata_normalize(combined_text)
    devices: list[dict[str, Any]] = []
    global_model_hint = _extract_brand_or_model_hint(text)

    # Case 0: Multi-line OCR device table (e.g. screenshot containing 1NB01..5NB02 rows)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    ocr_table = _parse_multiline_ocr_table(lines)
    if ocr_table:
        return ocr_table

    # Case 1: explicit range expressions like "1-8号150k，9-11号100k" or "1-4台是60k 5-12是110k"
    range_matches = re.findall(
        r"(\d{1,2})\s*[-~到至]\s*(\d{1,2})\s*(?:[号台]\s*(?:(?:为|是|配|用)\s*)?|(?:为|是|配|用)\s*)(\d{2,4})\s*(?:[kK][wW]?|千瓦)",
        text,
    )
    if range_matches:
        expanded: dict[int, float] = {}
        for start_s, end_s, kw_s in range_matches:
            s_i, e_i, kw_f = int(start_s), int(end_s), float(kw_s)
            if 1 <= s_i <= e_i <= 100:
                for idx in range(s_i, e_i + 1):
                    expanded[idx] = kw_f
        if expanded:
            for idx in sorted(expanded):
                row: dict[str, Any] = {"name": f"NB{idx:02d}", "power_kw": expanded[idx]}
                if global_model_hint:
                    row["model"] = global_model_hint
                devices.append(row)
            return devices

    # Case 2: Contract/OCR rows with model name + quantity (e.g. "SG20RT 1", "SG100CX ... 6")
    # Also supports Chinese "SG20RT 1台", "SUN2000-100KTL * 4"
    model_qty_pat = re.compile(
        r"(?i)(?<![A-Za-z0-9])((?:SG|SUN2000|JDZGL|GW|GCI)[A-Z0-9._-]{2,24})(?![A-Za-z0-9])"
        r"[^\n\r]{0,40}?(?:\*|数量[:：]?\s*|[\s,|/])(\d{1,2})\s*(?:台|套|个|(?![0-9])|$)"
    )
    qty_hits: list[tuple[str, int]] = []
    for line in text.splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        # Skip model filename mentions like SG100-150K系列_V1.1.29.xlsx
        if ".xlsx" in line_s.lower() or "系列" in line_s:
            continue
        for m in model_qty_pat.finditer(line_s):
            model_code = m.group(1).strip()
            qty = int(m.group(2))
            if 1 <= qty <= 60 and any(ch.isdigit() for ch in model_code):
                # Avoid matching e.g. voltage/unit numbers if line is single device spec with NB01
                if not re.match(r"^(?:\d*NB\d+|#\d+)", line_s, re.I):
                    qty_hits.append((model_code, qty))
    if qty_hits:
        for model_code, qty in qty_hits:
            kw = infer_power_kw_from_model(model_code)
            for _ in range(qty):
                devices.append({"model": model_code, "power_kw": kw})
        return devices

    # Case 3: Per-device named rows like "1NB01 地址7 150kW" or "NB01 1 20kW"
    per_dev_pat = re.compile(
        r"(?i)(?:^|\n)\s*(?:\d+\s+)?(\d*NB\d+|#\d+逆变器|逆变器\d+)(?![A-Za-z0-9])([^\n\r]*)"
    )
    for m in per_dev_pat.finditer(text):
        dname = m.group(1).strip()
        rest = m.group(2)
        m_addr = re.search(r"(?:通讯地址|地址|addr)[:：\s=]*(\d{1,3})", rest, re.I)
        m_kw = re.search(r"(\d{2,4})\s*[kK][wW]", rest)
        m_sn = re.search(r"(?:ESN|SN)[:：\s=]*([A-Za-z0-9_-]{2,32})", rest, re.I)
        m_mod = re.search(
            r"(?i)(?<![A-Za-z0-9])((?:SG|SUN2000|JDZGL|GW|GCI)[A-Z0-9._-]{2,24})(?![A-Za-z0-9])",
            rest,
        )
        devices.append(
            {
                "name": dname,
                "address": int(m_addr.group(1)) if m_addr else None,
                "power_kw": float(m_kw.group(1)) if m_kw else None,
                "esn": m_sn.group(1) if m_sn else None,
                "model": m_mod.group(1) if m_mod else None,
            }
        )
    if devices:
        return devices

    # Case 4: Grouped capacity specs like "型号阳光 容量1台20 1台400 1台50 6台1000 6台1100 通信地址1-12"
    grouped = _parse_grouped_device_spec(text)
    if grouped:
        return grouped
    return devices


def _parse_grouped_device_spec(text: str) -> list[dict[str, Any]]:
    """Parse grouped count+capacity expressions and validate count vs. address span."""
    group_pat = re.compile(
        r"(?<![第#＃\d.])(\d{1,2})\s*[台个]\s*(\d+(?:\.\d+)?)\s*(?:kW|kw|KW|千瓦)?(?!\s*[-~～])"
    )
    groups: list[tuple[int, float]] = []
    for m in group_pat.finditer(text):
        cnt = int(m.group(1))
        kw = float(m.group(2))
        if 1 <= cnt <= 80 and 1.0 <= kw <= 10000.0:
            groups.append((cnt, kw))
    if not groups:
        return []

    total_grouped = sum(cnt for cnt, _ in groups)
    if not 1 <= total_grouped <= 80:
        return []

    def _fmt_kw(val: float) -> str:
        return str(int(val)) if val.is_integer() else f"{val:g}"

    detail = "、".join(f"{_fmt_kw(kw)}kW×{cnt}" for cnt, kw in groups)

    # Check explicit total count statement if any (excluding the group patterns themselves)
    stripped_groups = group_pat.sub(" ", text)
    m_total = re.search(
        r"(?:共|合计|总共|一共|实际(?:就是|有)?)\s*(\d{1,2})\s*[台个]", stripped_groups
    )
    if m_total:
        explicit_total = int(m_total.group(1))
        if explicit_total != total_grouped:
            raise ValueError(
                f"检测到总台数与容量分组明细不一致：文中提到 {explicit_total} 台，"
                f"但按容量分组合计为 {total_grouped} 台（{detail}），请核对后再继续。"
            )

    # Check address span consistency if provided
    start_addr: int | None = None
    m_addr_range = re.search(
        r"(?:通[讯信]地址|Modbus地址|地址)\s*(?:为|是|:|：)?\s*(\d{1,3})\s*[-~～到至]\s*(\d{1,3})",
        text,
        re.I,
    )
    if m_addr_range:
        s_a = int(m_addr_range.group(1))
        e_a = int(m_addr_range.group(2))
        if not (1 <= s_a <= e_a <= 247):
            raise ValueError(f"通信地址范围 {s_a}-{e_a} 超出有效范围（1–247）")
        addr_count = e_a - s_a + 1
        if addr_count != total_grouped:
            raise ValueError(
                f"检测到设备台数与通信地址范围不一致：按容量分组共 {total_grouped} 台（{detail}），"
                f"但通信地址 {s_a}-{e_a} 覆盖 {addr_count} 个地址，请核对实际台数与地址分配后再继续。"
            )
        start_addr = s_a

    model_hint = _extract_brand_or_model_hint(text)

    devices: list[dict[str, Any]] = []
    idx = 0
    for cnt, kw in groups:
        for _ in range(cnt):
            idx += 1
            row: dict[str, Any] = {
                "order": idx,
                "name": f"NB{idx:02d}",
                "power_kw": kw,
            }
            if model_hint:
                row["model"] = model_hint
            if start_addr is not None:
                row["address"] = start_addr + idx - 1
            devices.append(row)
    return devices


def unicodedata_normalize(text: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFKC", text or "")


def _parse_algo_options(
    prompt: str, base_algo_exists: bool, previous_algo: AlgoOptions | None
) -> AlgoOptions:
    base = previous_algo or AlgoOptions()
    p = unicodedata_normalize(prompt)
    update_algo = base_algo_exists or base.update_algo or any(
        kw in p for kw in ("算法", "群调", "视在功率", "铭牌功率因数", "功率因数", "XN")
    )
    ratio = base.apparent_power_ratio
    m_ratio = re.search(r"视在功率[^\d]{0,12}(\d+(?:\.\d+)?)\s*倍", p)
    if m_ratio:
        ratio = _fmt_decimal_str(Decimal(m_ratio.group(1)))

    pf = base.power_factor
    m_pf = re.search(r"功率因数[^\d]{0,10}(0\.\d+|1(?:\.0+)?)", p)
    if m_pf:
        pf = _fmt_decimal_str(Decimal(m_pf.group(1)))

    minimal = base.minimal_params or ("只写逆变器容量" in p or "只填" in p)
    return AlgoOptions(
        update_algo=update_algo,
        apparent_power_ratio=ratio,
        power_factor=pf,
        minimal_params=minimal,
    )


def _apply_followup_delta(prompt: str, previous_plan: DevicePlan) -> DevicePlan | None:
    """Apply follow-up edits to an existing DevicePlan when no new device file is sent."""
    p = unicodedata_normalize(prompt).strip()
    if not previous_plan.devices:
        return None
    devices = [copy.deepcopy(d) for d in previous_plan.devices]
    notes = list(previous_plan.notes)
    changed = False

    # Edit specific device by name or #index
    # e.g. "把NB02的通讯地址改成12，容量改成110kW" or "第3台SN改成ABC123"
    target_idx: int | None = None
    m_dev = re.search(r"(?i)(?<![A-Za-z0-9])(\d*NB\d+)(?![A-Za-z0-9])", p)
    if m_dev:
        tname = m_dev.group(1).upper()
        for idx, dev in enumerate(devices):
            if dev.name.upper() == tname:
                target_idx = idx
                break
    if target_idx is None:
        m_ord = re.search(r"(?:第|#|＃)\s*(\d{1,2})\s*[台个号]?", p)
        if m_ord:
            num = int(m_ord.group(1))
            if 1 <= num <= len(devices):
                target_idx = num - 1

    if target_idx is not None:
        dev = devices[target_idx]
        m_addr = re.search(
            r"(?:通讯地址|Modbus地址|地址)\s*(?:改成|改为|设为|为|=|:|：)?\s*(\d{1,3})", p, re.I
        )
        if m_addr:
            new_addr = _parse_int(m_addr.group(1), "通讯地址", 1, 247)
            if any(i != target_idx and d.address == new_addr for i, d in enumerate(devices)):
                raise ValueError(f"通讯地址 {new_addr} 与其他设备冲突")
            dev.address = new_addr
            dev.address_assumed = False
            changed = True

        m_kw = re.search(
            r"(?:容量|额定功率|功率)\s*(?:改成|改为|设为|为|=|:|：)?\s*(\d+(?:\.\d+)?)\s*(?:kW|kw|KW)?",
            p,
        )
        if m_kw:
            dev.power_kw = float(m_kw.group(1))
            changed = True

        m_sn = re.search(
            r"(?:SN|ESN|序列号)\s*(?:改成|改为|设为|为|=|:|：)?\s*([A-Za-z0-9_-]{2,40})", p, re.I
        )
        if m_sn:
            dev.esn = m_sn.group(1)
            dev.esn_assumed = False
            changed = True

        m_port = re.search(
            r"(?:串口|COM)\s*(?:改成|改为|设为|为|=|:|：)?\s*(?:COM)?(\d{1,2})", p, re.I
        )
        if m_port:
            dev.com_port = int(m_port.group(1))
            changed = True

    # Adjust total device count up/down
    m_count = re.search(r"(?:改成|改为|换成|增至|增加到|减少到|扩到)\s*(\d{1,2})\s*[台个]", p)
    if m_count and target_idx is None:
        if _extract_brand_or_model_hint(p):
            return None
        new_n = int(m_count.group(1))
        if 1 <= new_n <= 80 and new_n != len(devices):
            template = devices[-1]
            if new_n < len(devices):
                devices = devices[:new_n]
            else:
                used_addrs = {d.address for d in devices}
                used_names = {d.name.upper() for d in devices}
                used_esns = {d.esn for d in devices if d.esn}
                for k in range(len(devices) + 1, new_n + 1):
                    cand_name = f"NB{k:02d}"
                    while cand_name.upper() in used_names:
                        cand_name += "_"
                    used_names.add(cand_name.upper())
                    addr = next(a for a in range(1, 248) if a not in used_addrs)
                    used_addrs.add(addr)
                    esn = cand_name
                    while esn in used_esns:
                        esn = f"{cand_name}_{addr}"
                    used_esns.add(esn)
                    devices.append(
                        PlannedDevice(
                            order=k,
                            name=cand_name,
                            address=addr,
                            esn=esn,
                            esn_assumed=True,
                            address_assumed=True,
                            power_kw=template.power_kw,
                            model_hint=template.model_hint,
                            com_port=template.com_port,
                            baudrate=template.baudrate,
                        )
                    )
            changed = True

    algo = _parse_algo_options(p, previous_plan.algo.update_algo, previous_plan.algo)
    if algo != previous_plan.algo:
        changed = True

    if not changed:
        return None
    return DevicePlan(
        devices=devices,
        algo=algo,
        expand_north_to_devices=previous_plan.expand_north_to_devices or ("扩" in p or "换成" in p),
        notes=notes,
    )


async def extract_device_plan(
    *,
    prompt: str,
    image_texts: list[str],
    device_table_files: list[tuple[str, bytes]],
    base_devices: list[ET.Element],
    base_algo_exists: bool,
    previous_plan: DevicePlan | None = None,
    llm_extractor: Any | None = None,
) -> DevicePlan:
    """Build a DevicePlan from uploaded tables, OCR, prompt text, and optional LLM assist."""
    combined_text_parts = []
    if prompt.strip():
        combined_text_parts.append(prompt.strip())
    for idx, txt in enumerate(image_texts, 1):
        if txt.strip():
            combined_text_parts.append(f"[图片{idx}]\n{txt.strip()}")
    combined_text = "\n\n".join(combined_text_parts)

    raw_rows: list[dict[str, Any]] = []
    for fname, data in device_table_files:
        if fname.lower().endswith(".xlsx"):
            for sname, rows in read_xlsx_sheets(data):
                # Prefer explicit 南向设备 sheet when present in combined workbook
                if "南向设备" in norm_signal(sname) or len(raw_rows) == 0:
                    extracted = _parse_device_rows_from_table(rows)
                    if extracted:
                        if "南向设备" in norm_signal(sname):
                            raw_rows = extracted
                        else:
                            raw_rows = raw_rows + extracted
        elif fname.lower().endswith(".csv"):
            raw_rows.extend(_parse_device_rows_from_table(_read_csv_rows(data)))

    parsed_text_rows = (
        _parse_text_and_ocr_devices(combined_text) if (not raw_rows and combined_text) else []
    )
    prompt_brand_hint = _extract_brand_or_model_hint(prompt)
    prev_hints = {
        norm_signal(d.model_hint).casefold()
        for d in (previous_plan.devices if previous_plan else [])
        if d.model_hint
    }
    brand_switched = bool(
        prompt_brand_hint
        and (
            re.search(r"换成|改成|替换为|换一下", prompt)
            or (prev_hints and norm_signal(prompt_brand_hint).casefold() not in prev_hints)
        )
    )

    # Follow-up edit on existing plan when no new table/image/text specs or brand switch
    if (
        not raw_rows
        and not parsed_text_rows
        and not image_texts
        and previous_plan is not None
        and not brand_switched
    ):
        delta = _apply_followup_delta(prompt, previous_plan)
        if delta is not None:
            return delta

    # Deterministic OCR / text / table extraction ALWAYS runs first
    if not raw_rows and parsed_text_rows:
        raw_rows = parsed_text_rows

    # Handle bare count prompts like "修改成15个设备" before touching any model
    m_target_count = re.search(
        r"(\d{1,2})\s*(?:个|台)\s*(?:设备|逆变器)", unicodedata_normalize(prompt)
    )
    target_count = int(m_target_count.group(1)) if m_target_count else None

    llm_data: dict[str, Any] | None = None
    llm_model_location = "none"
    if not raw_rows and not target_count and combined_text and llm_extractor is not None:
        try:
            raw_payload = await llm_extractor(DEVICE_EXTRACTION_SYSTEM_PROMPT, combined_text)
        except Exception:
            raw_payload = None
        else:
            llm_data = _validate_llm_device_payload(raw_payload)
        if llm_data is not None:
            owner = getattr(llm_extractor, "__self__", None)
            llm_model_location = "local" if getattr(owner, "local", True) else "remote"
            if isinstance(llm_data.get("devices"), list) and llm_data["devices"]:
                raw_rows = list(llm_data["devices"])
            elif llm_data.get("target_count") is not None:
                target_count = int(llm_data["target_count"])

    if not raw_rows and target_count and 1 <= target_count <= 80:
        bare_model = _extract_brand_or_model_hint(prompt)
        for k in range(1, target_count + 1):
            row: dict[str, Any] = {"order": k, "name": f"NB{k:02d}"}
            if bare_model:
                row["model"] = bare_model
            raw_rows.append(row)

    if (
        not raw_rows
        and not image_texts
        and not device_table_files
        and previous_plan
        and previous_plan.devices
    ):
        raw_rows = [
            {
                "order": d.order,
                "name": d.name,
                "address": d.address,
                "esn": "" if d.esn_assumed else d.esn,
                "power_kw": d.power_kw,
                "model": d.model_hint,
                "com_port": d.com_port,
                "baudrate": d.baudrate,
            }
            for d in previous_plan.devices
        ]

    # Keep base backup south devices only when no failing screenshot/table was uploaded
    if not raw_rows and not image_texts and not device_table_files and base_devices:
        for idx, tag in enumerate(base_devices, 1):
            raw_rows.append(
                {
                    "order": idx,
                    "name": (tag.findtext("BusiName") or f"NB{idx:02d}").strip(),
                    "address": int(tag.attrib.get("id", str(idx))),
                    "esn": (tag.findtext("ESN") or "").strip(),
                    "com_port": int(tag.findtext("ComPort", "1") or 1),
                    "baudrate": int(tag.findtext("Baudrate", "9600") or 9600),
                }
            )

    if not raw_rows:
        raise ValueError(
            "未能识别到南向设备列表，请补充设备清单表格、截图或文字说明（如台数、型号、容量）"
        )

    # Normalize planned devices and fill non-conflicting defaults
    old_by_name = {(d.findtext("BusiName") or "").strip(): d for d in base_devices}
    notes: list[str] = []
    explicit_addrs: set[int] = set()
    for r in raw_rows:
        if r.get("address") is not None and str(r.get("address")).strip():
            explicit_addrs.add(_parse_int(r["address"], "通讯地址", 1, 247))

    used_names: set[str] = set()
    used_addrs: set[int] = set()
    used_esns: set[str] = set()
    devices: list[PlannedDevice] = []
    next_addr = 1
    assumed_esn_count = 0
    assumed_addr_count = 0

    for idx, row in enumerate(raw_rows, 1):
        order = int(row.get("order") or idx)
        name = str(row.get("name") or "").strip() or f"NB{idx:02d}"
        if name in used_names:
            raise ValueError(f"南向设备名称重复：{name}")
        used_names.add(name)

        raw_addr = row.get("address")
        if raw_addr is not None and str(raw_addr).strip():
            addr = _parse_int(raw_addr, f"{name} 通讯地址", 1, 247)
            addr_assumed = False
        else:
            while next_addr in explicit_addrs or next_addr in used_addrs:
                next_addr += 1
            if next_addr > 247:
                raise ValueError("Modbus 通讯地址超出 1–247 范围")
            addr = next_addr
            addr_assumed = True
            assumed_addr_count += 1
        if addr in used_addrs:
            raise ValueError(f"Modbus 通讯地址重复：{addr}")
        used_addrs.add(addr)

        model_hint = str(row.get("model") or "").strip()
        raw_kw = row.get("power_kw")
        power_kw: float | None = None
        if raw_kw is not None and str(raw_kw).strip():
            m_kw = re.search(r"\d+(?:\.\d+)?", str(raw_kw))
            if m_kw:
                power_kw = float(m_kw.group(0))
        if power_kw is None and model_hint:
            power_kw = infer_power_kw_from_model(model_hint)

        raw_esn = str(row.get("esn") or "").strip()
        if raw_esn:
            esn = raw_esn
            esn_assumed = False
        else:
            old_match = old_by_name.get(name)
            old_esn = (old_match.findtext("ESN") or "").strip() if old_match is not None else ""
            if old_esn and old_esn != "255" and old_esn not in used_esns:
                esn = old_esn
            else:
                esn = name if name not in used_esns and name != "255" else str(addr)
            esn_assumed = True
            assumed_esn_count += 1
        if esn in used_esns or esn == "255":
            raise ValueError(f"设备 {name} 的 ESN 重复或使用了保留值 255：{esn}")
        used_esns.add(esn)

        com_port: int | None = None
        if row.get("com_port") is not None and str(row.get("com_port")).strip():
            m_com = re.search(r"\d+", str(row["com_port"]))
            if m_com:
                com_port = _parse_int(m_com.group(0), "串口", 1, 32)
        baudrate: int | None = None
        if row.get("baudrate") is not None and str(row.get("baudrate")).strip():
            baudrate = _parse_int(row["baudrate"], "波特率", 300, 115200)

        devices.append(
            PlannedDevice(
                order=order,
                name=name,
                address=addr,
                esn=esn,
                esn_assumed=esn_assumed,
                address_assumed=addr_assumed,
                power_kw=power_kw,
                model_hint=model_hint,
                com_port=com_port,
                baudrate=baudrate,
            )
        )

    devices.sort(key=lambda d: d.order)
    for new_ord, dev in enumerate(devices, 1):
        dev.order = new_ord

    if assumed_addr_count:
        addr_span = f"{devices[0].address}–{devices[-1].address}"
        notes.append(f"清单未提供实际 Modbus 通讯地址，已按顺序分配 {addr_span}。")
    if assumed_esn_count:
        notes.append("未提供实际 ESN/SN 的设备已暂用设备名占位，现场联调或导出后请核对真实 ESN。")

    algo = _parse_algo_options(
        prompt, base_algo_exists, previous_plan.algo if previous_plan else None
    )
    expand_north = any(
        kw in unicodedata_normalize(prompt)
        for kw in ("换", "改", "扩", "新增", "补充")
    ) or bool(llm_data and llm_data.get("expand_north_to_devices"))
    return DevicePlan(
        devices=devices,
        algo=algo,
        expand_north_to_devices=expand_north,
        notes=notes,
        llm_model_location=llm_model_location,
    )


def _validate_llm_device_payload(payload: Any) -> dict[str, Any] | None:
    """Strictly validate optional local-LLM extraction JSON before converting to DevicePlan."""
    if not isinstance(payload, dict):
        return None
    raw_devices = payload.get("devices")
    valid_devices: list[dict[str, Any]] = []
    if isinstance(raw_devices, list):
        for item in raw_devices:
            if not isinstance(item, dict):
                return None
            name = str(item.get("name") or "").strip()
            model = str(item.get("model") or "").strip()
            if not name and not model:
                return None
            addr_raw = item.get("address")
            if addr_raw is not None and str(addr_raw).strip():
                try:
                    addr_val = int(str(addr_raw).strip())
                except ValueError:
                    return None
                if not (1 <= addr_val <= 247):
                    return None
            kw_raw = item.get("power_kw") or item.get("capacity")
            if kw_raw is not None and str(kw_raw).strip():
                try:
                    kw_val = float(str(kw_raw).strip())
                except ValueError:
                    return None
                if not (0 < kw_val <= 10000):
                    return None
            valid_devices.append(item)

    raw_tc = payload.get("target_count")
    target_count: int | None = None
    if raw_tc is not None and str(raw_tc).strip():
        try:
            target_count = int(str(raw_tc).strip())
        except ValueError:
            return None
        if not (1 <= target_count <= 80):
            return None

    if not valid_devices and target_count is None:
        return None
    return {
        "devices": valid_devices,
        "target_count": target_count,
        "expand_north_to_devices": bool(payload.get("expand_north_to_devices", False)),
    }


# ---------------------------------------------------------------------------
# South model selection & South XML assembly
# ---------------------------------------------------------------------------


def _match_model_for_device(
    dev: PlannedDevice,
    *,
    uploaded_models: list[SouthModel],
    backup_models: dict[int, SouthModel],
    kb_models: list[SouthModel],
    force_single_uploaded: bool,
) -> SouthModel:
    if len(uploaded_models) == 1 and force_single_uploaded:
        return uploaded_models[0]

    # Build deduplicated search pool prioritizing uploaded -> backup -> knowledge base
    pool: list[SouthModel] = []
    seen: set[str] = set()
    for m in [*uploaded_models, *backup_models.values(), *kb_models]:
        if m.sha256 not in seen:
            seen.add(m.sha256)
            pool.append(m)

    if not pool:
        raise ValueError(
            "未找到可用的南向型号点表（.xlsx），请随消息一起上传对应厂家的南向点表文件"
        )

    hint = norm_signal(dev.model_hint).casefold()
    if hint:
        # 1. Exact source filename / stem / model name / version match
        exact = [
            m
            for m in pool
            if hint in {
                norm_signal(m.source_name).casefold(),
                norm_signal(Path(m.source_name).stem).casefold(),
                norm_signal(m.name).casefold(),
                norm_signal(m.version).casefold(),
            }
        ]
        if len(exact) == 1:
            return exact[0]

        # 2. Substring match on filename/model
        sub = [
            m
            for m in pool
            if hint in norm_signal(m.source_name).casefold()
            or norm_signal(m.name).casefold() in hint
        ]
        if len(sub) == 1:
            return sub[0]

        # 3. Vendor family hints (Sungrow SG*, Huawei SUN2000*, Ginlong JDZGL*)
        if hint.startswith("sg") or any(k in hint for k in ("阳光", "阳关", "sungrow")):
            sg_pool = [
                m
                for m in pool
                if "sg" in m.name.casefold()
                or "sg" in m.source_name.casefold()
                or "阳光" in m.manufacturer
            ]
            if len(sg_pool) == 1:
                return sg_pool[0]
            if sg_pool:
                if dev.power_kw and dev.power_kw <= 99:
                    prefer = [m for m in sg_pool if "33-110" in m.source_name or "33-110" in m.name]
                    if prefer:
                        return prefer[0]
                if dev.power_kw and dev.power_kw >= 100:
                    prefer = [
                        m for m in sg_pool if "100-150" in m.source_name or "100-150" in m.name
                    ]
                    if prefer:
                        return prefer[0]
                return sg_pool[0]

        if any(k in hint for k in ("sun2000", "huawei", "华为")) or hint in {"3.0", "5.0"}:
            hw_pool = [
                m
                for m in pool
                if m.is_huawei
                and (
                    "sun2000" in m.name.casefold()
                    or "sun2000" in m.source_name.casefold()
                    or m.manufacturer.casefold() in {"huawei", "华为"}
                )
            ] or [m for m in pool if m.is_huawei]
            if hw_pool:
                ver_want = (
                    "3.0"
                    if ("3.0" in hint or dev.power_kw == 150)
                    else ("5.0" if ("5.0" in hint or dev.power_kw == 100) else "")
                )
                if ver_want:
                    matched = [
                        m
                        for m in hw_pool
                        if (ver_want in m.version or ver_want in m.source_name)
                        and "精简" not in m.source_name
                    ] or [
                        m for m in hw_pool if ver_want in m.version or ver_want in m.source_name
                    ]
                    if matched:
                        return matched[0]
                preferred_3 = [
                    m
                    for m in hw_pool
                    if "3.0" in m.version and "精简" not in m.source_name
                ]
                if preferred_3:
                    return preferred_3[0]
                preferred_5 = [
                    m
                    for m in hw_pool
                    if "5.0" in m.version and "精简" not in m.source_name
                ]
                if preferred_5:
                    return preferred_5[0]
                return hw_pool[0]

        if "jdzgl" in hint or "bd7" in hint or "锦浪" in hint:
            jl_pool = [
                m for m in pool if "jdzgl" in m.source_name.casefold() or "锦浪" in m.manufacturer
            ]
            if jl_pool:
                if "bd7" in hint:
                    bd7 = [
                        m
                        for m in jl_pool
                        if "bd7" in m.source_name.casefold() or "bd7" in m.name.casefold()
                    ]
                    if bd7:
                        return bd7[0]
                return jl_pool[0]

    # No explicit model string — check power hint against uploaded/backup models first
    if uploaded_models:
        if len(uploaded_models) == 1:
            return uploaded_models[0]
        if dev.power_kw == 150:
            v3 = [m for m in uploaded_models if m.is_huawei and "3.0" in m.version]
            if v3:
                return v3[0]
        if dev.power_kw == 100:
            v5 = [m for m in uploaded_models if m.is_huawei and "5.0" in m.version]
            if v5:
                return v5[0]

    if len(backup_models) == 1 and not hint:
        return next(iter(backup_models.values()))

    if dev.power_kw in {100.0, 150.0}:
        ver = "5.0" if dev.power_kw == 100.0 else "3.0"
        hw = [m for m in pool if m.is_huawei and ver in (m.version or m.source_name)]
        if hw:
            return hw[0]

    if len(pool) == 1 and not hint:
        return pool[0]

    available = "、".join(m.source_name for m in pool[:8])
    raise ValueError(
        f"未能为设备 {dev.name}（型号：{dev.model_hint or '未指定'}）确定唯一南向型号点表；"
        f"当前可用点表：{available}。请在对话中附带该设备的南向点表 .xlsx 或说明所用型号。"
    )


def _configure_south(
    *,
    plan: DevicePlan,
    device_models: dict[int, SouthModel],
    table_numbers: dict[str, int],
    base_devices: list[ET.Element],
    same_table_ids: set[int],
) -> tuple[ET.Element, dict[int, ET.Element], dict[int, SouthModel]]:
    """Build updated south_device.xml with non-overlapping StartAddress & AlarmAddress."""
    old_by_name = {(d.findtext("BusiName") or "").strip(): d for d in base_devices}
    old_by_id = {int(d.attrib["id"]): d for d in base_devices if d.attrib.get("id", "").isdigit()}
    endian_by_proto: dict[str, str] = {}
    for d in base_devices:
        p = (d.findtext("Protocol") or "").strip()
        e = (d.findtext("Endian") or "").strip()
        if p and e and p not in endian_by_proto:
            endian_by_proto[p] = e

    planned_nodes: list[tuple[PlannedDevice, ET.Element, SouthModel, int | None, int | None]] = []
    occupied_addrs: set[int] = set()
    occupied_alarms: set[int] = set()
    seen_com_addrs: set[tuple[str, int]] = set()

    for dev in plan.devices:
        model = device_models[dev.order]
        table_num = table_numbers[model.sha256]
        old = old_by_name.get(dev.name)
        ref = old if old is not None else old_by_id.get(dev.address)
        tag = copy.deepcopy(ref) if ref is not None else ET.Element("Tag")
        tag.set("id", str(dev.address))

        default_endian = endian_by_proto.get(
            model.protocol_code, "1" if model.protocol_code == "1" else "2"
        )
        com_port = str(dev.com_port) if dev.com_port is not None else (
            (ref.findtext("ComPort") if ref is not None else None) or "1"
        )
        if (com_port, dev.address) in seen_com_addrs:
            raise ValueError(f"串口 COM{com_port} 存在重复的 Modbus 从站地址：{dev.address}")
        seen_com_addrs.add((com_port, dev.address))
        baudrate = str(dev.baudrate) if dev.baudrate is not None else (
            (ref.findtext("Baudrate") if ref is not None else None) or "9600"
        )

        fields = {
            "ESN": dev.esn,
            "BusiName": dev.name,
            "Protocol": model.protocol_code,
            "Table": str(table_num),
            "Communication": "1",
            "ComPort": com_port,
            "Baudrate": baudrate,
            "DataBits": (ref.findtext("DataBits") if ref is not None else None) or "8",
            "StopBits": (ref.findtext("StopBits") if ref is not None else None) or "1",
            "Parity": (ref.findtext("Parity") if ref is not None else None) or "0",
            "Endian": default_endian,
            "Delay": (ref.findtext("Delay") if ref is not None else None) or "150",
            "Timeout": (ref.findtext("Timeout") if ref is not None else None) or "1",
            "IP": "0",
            "NetPort": "0",
            "IndividualReport": (
                (ref.findtext("IndividualReport") if ref is not None else None) or "0"
            ),
            "SecLevelSwitch": (
                (ref.findtext("SecLevelSwitch") if ref is not None else None) or "0"
            ),
            "PointNumber": str(model.point_count),
            "DeviceNumber": "1",
        }
        for key, value in fields.items():
            el = tag.find(key)
            if el is None:
                el = ET.SubElement(tag, key)
            el.text = value

        can_reuse_addrs = (
            old is not None
            and old.attrib.get("id") == str(dev.address)
            and old.findtext("Table") == str(table_num)
            and table_num in same_table_ids
        )
        old_start = old.findtext("StartAddress") if can_reuse_addrs else None
        old_alarm = old.findtext("AlarmAddress") if can_reuse_addrs else None
        start = int(old_start) if old_start else None
        alarm = int(old_alarm) if old_alarm else None

        if start is not None:
            seg = set(range(start, start + model.point_count))
            if start <= 0 or max(seg) >= 55000 or occupied_addrs.intersection(seg):
                start = None
            else:
                occupied_addrs.update(seg)
        if alarm is not None:
            if not (55001 <= alarm < 64000) or alarm in occupied_alarms:
                alarm = None
            else:
                occupied_alarms.add(alarm)

        planned_nodes.append((dev, tag, model, start, alarm))

    root = ET.Element("Device")
    by_order: dict[int, ET.Element] = {}
    models_by_order: dict[int, SouthModel] = {}
    cursor = 1
    for dev, tag, model, start, alarm in planned_nodes:
        if start is None:
            size = model.point_count
            while True:
                if cursor + size > 55000:
                    raise ValueError("南向内部地址空间（1–54999）已满")
                overlaps = occupied_addrs.intersection(range(cursor, cursor + size))
                if not overlaps:
                    break
                cursor = max(overlaps) + 1
            start = cursor
            occupied_addrs.update(range(start, start + size))
            cursor = start + size
        if alarm is None:
            alarm = next((a for a in range(55001, 64000) if a not in occupied_alarms), None)
            if alarm is None:
                raise ValueError("南向告警地址空间（55001–63999）已满")
            occupied_alarms.add(alarm)
        for key, val in (("StartAddress", start), ("AlarmAddress", alarm)):
            el = tag.find(key)
            if el is None:
                el = ET.SubElement(tag, key)
            el.text = str(val)
        by_order[dev.order] = tag
        models_by_order[dev.order] = model
        root.append(tag)
    validate_south_intervals(root)
    return root, by_order, models_by_order


def validate_south_intervals(south_root: ET.Element) -> None:
    """Verify no duplicate ComPort+slave IDs and no overlapping internal/alarm ranges."""
    seen_slaves: set[tuple[str, int]] = set()
    used_intervals: list[tuple[int, int, str]] = []
    used_alarms: set[int] = set()
    for tag in south_root.findall("Tag"):
        name = (tag.findtext("BusiName") or tag.attrib.get("id") or "").strip()
        com = (tag.findtext("ComPort") or "1").strip()
        addr = int(tag.attrib.get("id") or "0")
        if (com, addr) in seen_slaves:
            raise ValueError(f"串口 COM{com} 存在重复 Modbus 从站地址：{addr}")
        seen_slaves.add((com, addr))
        start = int(tag.findtext("StartAddress") or "0")
        pts = int(tag.findtext("PointNumber") or "0")
        if start <= 0 or pts <= 0 or start + pts - 1 >= 55000:
            raise ValueError(f"设备 {name} 的内部起始地址区间越界：{start}+{pts}")
        end = start + pts - 1
        for prev_start, prev_end, prev_name in used_intervals:
            if not (end < prev_start or start > prev_end):
                raise ValueError(
                    f"南向内部地址区间重叠：{prev_name} [{prev_start}-{prev_end}] "
                    f"与 {name} [{start}-{end}]"
                )
        used_intervals.append((start, end, name))
        alarm_raw = (tag.findtext("AlarmAddress") or "").strip()
        if alarm_raw:
            alarm = int(alarm_raw)
            if alarm in used_alarms:
                raise ValueError(f"南向告警地址重复：{alarm}")
            used_alarms.add(alarm)


# ---------------------------------------------------------------------------
# Synthetic CSV & Northbound (Mode A: 4-sheet, Mode B: 1-sheet, Mode C: backup adapt)
# ---------------------------------------------------------------------------


def _device_metric_addr_and_gain(
    dev_tag: ET.Element, model: SouthModel, metric_key: str
) -> tuple[int, Decimal]:
    pt = model.resolve_metric(metric_key)
    if pt is None:
        raise ValueError(f"型号 {model.source_name} 未找到语义点：{metric_key}")
    start = int(dev_tag.findtext("StartAddress") or "0")
    return start + pt.tag_id - 1, pt.gain


def _format_sum_expr(addrs: list[int], prefix: str = "YC", suffix: str = "") -> str:
    spaced = "( " + " + ".join(f"{prefix}:{a}" for a in addrs) + " )" + suffix
    if len(spaced) <= 238:
        return spaced
    compact = "(" + "+".join(f"{prefix}:{a}" for a in addrs) + ")" + suffix
    if len(compact) <= 240:
        return compact
    raise ValueError(f"合成表达式长度 ({len(compact)}) 超过数采E 240 字符上限")


class SyntheticStore:
    """Manages YC_Synthetic.csv (64900..) and YX_Synthetic.csv (64800..) safely."""

    def __init__(self, read_fn: Any):
        self.rows: dict[str, dict[int, dict[str, str]]] = {}
        self.bound: set[tuple[str, int]] = set()
        for kind, (code, _) in SYNTHETIC_BASE.items():
            raw = read_fn(f"agvc/{code}_Synthetic.csv")
            if raw:
                parsed = {
                    int(r["output_addr"]): r
                    for r in csv.DictReader(io.StringIO(_decode_text(raw)))
                    if r.get("output_addr", "").isdigit()
                }
            else:
                parsed = {}
            self.rows[kind] = parsed

    def clear_dynamic_inverter_yx(self) -> None:
        """Reset per-inverter synthetic YX slots while preserving demo and terminal rows."""
        yx_rows = self.rows.get("遥信", {})
        for addr, row in yx_rows.items():
            remark = row.get("remark", "")
            if row.get("is_used") == "1" and (
                re.match(r"^#\d+逆变器", remark)
                or "NOT YX:55" in row.get("expression", "")
                or "逆变器" in remark
            ):
                row["is_used"] = "0"
                row["expression"] = ""
                row["remark"] = f"用户自定义合成遥信点{addr - 64800}"

    def bind(self, kind: str, remark: str, expr: str, *, preferred_addr: int | None = None) -> int:
        code, base_addr = SYNTHETIC_BASE[kind]
        rows = self.rows[kind]
        norm_rem = norm_signal(remark)
        chosen: int | None = None
        if preferred_addr is not None and preferred_addr in range(base_addr, base_addr + 100):
            can_reuse = (kind, preferred_addr) not in self.bound or (
                rows[preferred_addr]["expression"] == expr
            )
            if can_reuse:
                chosen = preferred_addr
        if chosen is None:
            same_remark = [
                a
                for a, r in rows.items()
                if norm_signal(r.get("remark", "")) == norm_rem and r.get("is_used") == "1"
            ]
            if same_remark and (
                (kind, same_remark[0]) not in self.bound
                or rows[same_remark[0]]["expression"] == expr
            ):
                chosen = same_remark[0]
        if chosen is None:
            chosen = next(
                (
                    a
                    for a in range(base_addr, base_addr + 100)
                    if a not in rows or rows[a].get("is_used") != "1"
                ),
                None,
            )
        if chosen is None:
            raise ValueError(f"{kind} 合成点地址已用完")
        if len(expr) > 240:
            raise ValueError(f"{remark} 合成公式超过 240 字符上限")
        self.bound.add((kind, chosen))
        existing = rows.get(chosen, {})
        rows[chosen] = {
            "group_id": existing.get("group_id", f"SYN_{code}_{chosen - base_addr:02d}"),
            "is_used": "1",
            "output_addr": str(chosen),
            "output_type": code,
            "expression": expr,
            "remark": remark,
        }
        return chosen

    def active_kind(self, addr: int) -> str | None:
        for kind, rows in self.rows.items():
            row = rows.get(addr)
            if row and row.get("is_used") == "1":
                return kind
        return None

    def changes(self) -> dict[str, bytes]:
        out_changes: dict[str, bytes] = {}
        fields = ("group_id", "is_used", "output_addr", "output_type", "expression", "remark")
        for kind, (code, _) in SYNTHETIC_BASE.items():
            rows = self.rows.get(kind)
            if not rows:
                continue
            buf = io.StringIO(newline="")
            writer = csv.DictWriter(buf, fields, lineterminator="\r\n")
            writer.writeheader()
            for addr in sorted(rows):
                r = rows[addr]
                writer.writerow({k: r.get(k, "") for k in fields})
            out_changes[f"backup/agvc/{code}_Synthetic.csv"] = buf.getvalue().encode("utf-8")
        return out_changes


def _parse_sgcc_yaml(data: bytes) -> tuple[str, list[dict[str, Any]]]:
    """Parse sgcc.yaml / sgcc_trd.yaml preserving header before 'devices:'."""
    text = _decode_text(data)
    headings = list(re.finditer(r'(?m)^([ \t]+)"?devices"?:[ \t]*(?:\[\])?[ \t]*$', text))
    if len(headings) != 1:
        raise ValueError("底包北向 YAML 格式不支持，请确认是由数采E导出的 sgcc.yaml")
    header = text[: headings[0].start()].rstrip()
    body = text[headings[0].end() :]
    devices: list[dict[str, Any]] = []
    cur_dev: dict[str, Any] | None = None
    cur_tag: dict[str, str] | None = None

    for raw_line in body.splitlines():
        if not raw_line.strip():
            continue
        m_dev = re.match(r'^\s{4}-\s+"?deviceID"?\s*:\s*"?([^"\n]+)"?\s*$', raw_line)
        if m_dev:
            cur_dev = {"deviceID": m_dev.group(1).strip(), "esn": "", "tags": []}
            devices.append(cur_dev)
            cur_tag = None
            continue
        if cur_dev is not None:
            m_esn = re.match(r'^\s{8}"?esn"?\s*:\s*"?([^"\n]*)"?\s*$', raw_line)
            if m_esn:
                cur_dev["esn"] = m_esn.group(1).strip()
                continue
            m_tag = re.match(r'^\s{8}-\s+"?id"?\s*:\s*"?([^"\n]+)"?\s*$', raw_line)
            if m_tag:
                cur_tag = {"id": m_tag.group(1).strip()}
                cur_dev["tags"].append(cur_tag)
                continue
            if cur_tag is not None:
                m_kv = re.match(r'^\s{12}"?([A-Za-z0-9_]+)"?\s*:\s*(.*)\s*$', raw_line)
                if m_kv:
                    k, v = m_kv.group(1), m_kv.group(2).strip()
                    if v.startswith('"') and v.endswith('"'):
                        v = json.loads(v)
                    elif v.startswith("'") and v.endswith("'"):
                        v = v[1:-1]
                    cur_tag[k] = str(v)
    return header, devices


def _render_sgcc_yaml(
    header: str,
    devices_map: dict[int, list[dict[str, str]]],
    logger_esn: str,
    south_by_order: dict[int, ET.Element],
) -> bytes:
    def _quote(v: Any) -> str:
        return json.dumps(str(v), ensure_ascii=False)

    if not devices_map:
        return (header + '\n    "devices": []\n').encode("utf-8")
    identities: dict[int, str] = {255: logger_esn}
    for d in south_by_order.values():
        identities[int(d.attrib["id"])] = d.findtext("ESN") or ""
    lines = [header, '    "devices":']
    # Place 255 first, then south device IDs in ascending order
    ordered_dev_ids = sorted(devices_map.keys(), key=lambda x: (-1 if x == 255 else 0, x))
    for dev_id in ordered_dev_ids:
        tags = devices_map[dev_id]
        lines += [
            f'    -   "deviceID": {_quote(dev_id)}',
            f'        "esn": {_quote(identities.get(dev_id, str(dev_id)))}',
            '        "tags":',
        ]
        for tag in sorted(tags, key=lambda t: int(t["id"])):
            lines.append(f'        -   "id": {_quote(tag["id"])}')
            for k, v in tag.items():
                if k != "id":
                    lines.append(f"            {_quote(k)}: {_quote(v)}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _station_synthetic_expr(
    name: str,
    units: str,
    south_by_order: dict[int, ET.Element],
    models_by_order: dict[int, SouthModel],
) -> tuple[str, Decimal] | None:
    """Resolve station-level YC expression for sum/avg/margin points across all inverters."""
    n = len(south_by_order)
    if n == 0:
        return None
    u_norm = norm_signal(units)
    station_sum_avg: dict[str, tuple[str, str]] = {
        "A相电流": ("ia", ""),
        "B相电流": ("ib", ""),
        "C相电流": ("ic", ""),
        "全站有功功率": ("p", " * 0.001" if u_norm == "MW" else ""),
        "全站无功功率": ("q", " * 0.001" if u_norm in {"MVar", "MVAR"} else ""),
        "全站日发电量": ("e_day", " * 0.001" if u_norm == "MWh" else ""),
        "全站总发电量": ("e_total", " * 0.001" if u_norm == "MWh" else ""),
        "电网频率": ("freq", f" / {n}"),
        "全站功率因数": ("pf", f" / {n}"),
    }
    for ph in ("A", "B", "C"):
        denom = n * 1000 if u_norm in {"", "kV"} else n
        station_sum_avg[f"{ph}相电压"] = (f"u{ph.lower()}", f" / {denom}")

    if name in station_sum_avg:
        metric_key, suffix = station_sum_avg[name]
        addrs = [
            _device_metric_addr_and_gain(south_by_order[k], models_by_order[k], metric_key)[0]
            for k in sorted(south_by_order)
        ]
        return _format_sum_expr(addrs, "YC", suffix), Decimal("1")

    if name == "系统可增有功":
        expr = "YC:64115 - YC:64118" if u_norm != "MW" else "(YC:64115 - YC:64118) * 0.001"
        return expr, Decimal("1")
    if name == "系统可减有功":
        expr = "YC:64118 - YC:64116" if u_norm != "MW" else "(YC:64118 - YC:64116) * 0.001"
        return expr, Decimal("1")
    return None


def _match_north_row(
    *,
    kind: str,
    signal_name: str,
    units: str,
    status_desc: str,
    south_by_order: dict[int, ET.Element],
    models_by_order: dict[int, SouthModel],
    synthetic: SyntheticStore,
) -> tuple[int, int, Decimal, str | None] | None:
    """Resolve a single North point name into (device_id, internal_addr, yaml_gain, expr)."""
    name = norm_signal(signal_name).replace("＃", "#")
    if name in {"AGC增闭锁状态", "AVC增闭锁状态"} and "减闭锁" in norm_signal(status_desc):
        name = name.replace("增闭锁", "减闭锁")

    # 1. Fixed AGVC local station points (64001..64615)
    for key, addr in FIXED_LOCAL_MAP.get(kind, {}).items():
        if norm_signal(key) == name:
            u = norm_signal(units)
            gain = Decimal("1000") if u in {"MW", "MVar", "MVAR"} else Decimal("1")
            return (255, addr, gain, None)

    # 2. Terminal placeholder alarm/fault points
    if kind == "遥信" and name in {"终端(采集棒)告警", "终端(采集棒)故障", "终端告警", "终端故障"}:
        preferred = 64826 if "告警" in name else 64827
        syn_addr = synthetic.bind("遥信", name, "0", preferred_addr=preferred)
        return (255, syn_addr, Decimal("1"), "0")

    # 3. Per-inverter points: "#k逆变器<Signal>"
    m_inv = re.fullmatch(r"#?(\d+)#?逆变器(.+)", name)
    if m_inv:
        idx = int(m_inv.group(1))
        what = m_inv.group(2)
        if idx not in south_by_order:
            raise ValueError(
                f"北向点表引用第 {idx} 台逆变器，但南向清单仅有 {len(south_by_order)} 台"
            )
        dev_tag = south_by_order[idx]
        model = models_by_order[idx]
        if kind == "遥测":
            metric_key = NORTH_METRIC_ALIASES.get(what)
            if metric_key is None:
                return None
            addr, south_gain = _device_metric_addr_and_gain(dev_tag, model, metric_key)
            u = norm_signal(units)
            # Apply *1000 only when North asks for kV/MW/MVar/MWh above V/kW/kVar/kWh
            if u in {"kV", "MW", "MVar", "MVAR", "MWh"}:
                yaml_gain = south_gain * Decimal("1000")
            else:
                yaml_gain = south_gain
            return (int(dev_tag.attrib["id"]), addr, yaml_gain, None)

        yx_inv_names = {"通讯状态", "通信状态", "开关机状态", "故障状态", "故障停机状态"}
        if kind == "遥信" and what in yx_inv_names:
            start = int(dev_tag.findtext("StartAddress") or "1")
            alarm = int(dev_tag.findtext("AlarmAddress") or "55001")
            exprs = model.status_expressions(start, alarm)
            expr_key = (
                "通讯状态"
                if "通" in what
                else ("开关机状态" if "开关" in what else "故障状态")
            )
            expr = exprs.get(expr_key)
            if expr is None:
                return None
            syn_addr = synthetic.bind("遥信", f"#{idx}逆变器{what}", expr)
            return (255, syn_addr, Decimal("1"), expr)
        return None

    # 4. Station synthetic YC points (64900..)
    if kind == "遥测":
        st_match = _station_synthetic_expr(name, units, south_by_order, models_by_order)
        if st_match is not None:
            expr, yaml_gain = st_match
            syn_addr = synthetic.bind("遥测", name, expr)
            return (255, syn_addr, yaml_gain, expr)
    return None


def _parse_north_excel(
    filename: str,
    data: bytes,
    device_count: int,
    expand_north: bool,
) -> list[dict[str, str]]:
    """Parse either 4-sheet Chuzhou standard Excel or single-sheet side-by-side North Excel."""
    sheets = read_xlsx_sheets(data)
    parsed_rows: list[dict[str, str]] = []

    # Detect standard 4-sheet layout vs single-sheet multi-group layout
    sheet_map: dict[str, list[tuple[int, dict[str, str]]]] = {}
    for sname, rows in sheets:
        ns = norm_signal(sname)
        for kind in IOA_BASE:
            if ns in _north_kind_aliases(kind):
                sheet_map[kind] = rows
                break

    if sheet_map:
        for kind, base_ioa in IOA_BASE.items():
            rows = sheet_map.get(kind, [])
            if not rows:
                continue
            hdr_info = _find_header_row(rows, ("信号名称", "点名"))
            if hdr_info is None:
                continue
            hdr_line, headers = hdr_info
            # Map column letters by header name (preserves alignment when col A is a group label!)
            hdr_map = {v: k for k, v in headers.items()}
            col_no = next((hdr_map[h] for h in ("点号",) if h in hdr_map), None)
            ioa_keys = ("104地址", "信息体地址", "IOA", "地址")
            col_ioa = next((hdr_map[h] for h in ioa_keys if h in hdr_map), None)
            col_name = next((hdr_map[h] for h in ("信号名称", "点名") if h in hdr_map), None)
            col_unit = hdr_map.get("单位")
            col_dead = hdr_map.get("死区值")
            col_state = hdr_map.get("状态")
            col_ch = hdr_map.get("通道")
            if not col_name or (not col_no and not col_ioa):
                continue

            kind_rows: list[dict[str, str]] = []
            for line_no, vals in rows:
                if line_no <= hdr_line:
                    continue
                sig_name = vals.get(col_name, "").strip()
                if not sig_name:
                    continue
                if col_ioa and vals.get(col_ioa, "").strip():
                    ioa = _parse_int(vals[col_ioa], f"{kind} 104 地址", 1, 65535)
                elif col_no and vals.get(col_no, "").strip():
                    pt_no = _parse_int(vals[col_no], f"{kind} 点号", 0, 16383)
                    ioa = base_ioa + pt_no
                else:
                    continue
                kind_rows.append(
                    {
                        "kind": kind,
                        "ioa": str(ioa),
                        "name": sig_name,
                        "unit": vals.get(col_unit, "").strip() if col_unit else "",
                        "deadband": vals.get(col_dead, "0").strip() if col_dead else "0",
                        "status": vals.get(col_state, "").strip() if col_state else "",
                        "channel": vals.get(col_ch, "").strip().lower() if col_ch else "",
                    }
                )

            # Optional auto-expansion when North Excel has fewer inverters than South plan
            if expand_north and kind in {"遥测", "遥信"}:
                kind_rows = _expand_north_rows_if_needed(kind, kind_rows, device_count)
            parsed_rows.extend(kind_rows)
        return parsed_rows

    # Single-sheet side-by-side layout (e.g. Chizhou 380V)
    for _, rows in sheets:
        if len(rows) < 2:
            continue
        # Find header row containing multiple "信号名称" or "名称" columns
        for hdr_line, hdr_vals in rows[:6]:
            cols = sorted(hdr_vals.keys(), key=lambda c: (len(c), c))
            groups: list[tuple[str, str]] = []  # (ioa_col, name_col)
            for i, c in enumerate(cols):
                val = norm_signal(hdr_vals[c])
                if any(k in val for k in ("信号名称", "点名", "名称")):
                    # Look backwards 1-2 columns for an address/point column
                    ioa_col = ""
                    for prev_c in reversed(cols[:i]):
                        pv = norm_signal(hdr_vals[prev_c])
                        if any(k in pv for k in ("信息体地址", "104地址", "地址", "点号", "IOA")):
                            ioa_col = prev_c
                            break
                    if ioa_col:
                        groups.append((ioa_col, c))
            if not groups:
                continue
            for line_no, vals in rows:
                if line_no <= hdr_line:
                    continue
                for ioa_col, name_col in groups:
                    sig_name = vals.get(name_col, "").strip()
                    ioa_raw = vals.get(ioa_col, "").strip()
                    if not sig_name or not ioa_raw or not re.fullmatch(r"\d+", ioa_raw):
                        continue
                    ioa = int(ioa_raw)
                    kind = next((k for k, end in IOA_END.items() if IOA_BASE[k] <= ioa < end), None)
                    if kind:
                        parsed_rows.append(
                            {
                                "kind": kind,
                                "ioa": str(ioa),
                                "name": sig_name,
                                "unit": "",
                                "deadband": "0",
                                "status": "",
                                "channel": "",
                            }
                        )
            if parsed_rows:
                return parsed_rows
    raise ValueError(f"{filename} 未识别到有效北向 104 点表结构")


def _expand_north_rows_if_needed(
    kind: str, rows: list[dict[str, str]], target_n: int
) -> list[dict[str, str]]:
    """Expand per-inverter rows (#1..#M -> #1..#N) if North sheet has fewer units."""
    inv_nums = []
    for r in rows:
        m = re.match(r"^\s*[#＃]?(\d+)[#＃]?逆变器", r["name"])
        if m:
            inv_nums.append(int(m.group(1)))
    if not inv_nums:
        return rows
    max_m = max(inv_nums)
    if max_m >= target_n or max_m < 1:
        return rows

    template = [r for r in rows if re.match(rf"^\s*[#＃]?{max_m}[#＃]?逆变器", r["name"])]
    if not template:
        return rows
    expanded = list(rows)
    next_ioa = max(int(r["ioa"]) for r in rows) + 1
    for inv_idx in range(max_m + 1, target_n + 1):
        for tmpl in template:
            new_name = re.sub(rf"^[#＃]?{max_m}[#＃]?逆变器", f"#{inv_idx}逆变器", tmpl["name"])
            expanded.append(
                {
                    "kind": kind,
                    "ioa": str(next_ioa),
                    "name": new_name,
                    "unit": tmpl["unit"],
                    "deadband": tmpl["deadband"],
                    "status": tmpl["status"],
                    "channel": tmpl["channel"],
                }
            )
            next_ioa += 1
    return expanded


def _adapt_backup_north(
    *,
    existing_yaml: bytes,
    south_by_order: dict[int, ET.Element],
    models_by_order: dict[int, SouthModel],
    old_models_by_table: dict[int, SouthModel],
    old_south_by_id: dict[int, ET.Element],
    synthetic: SyntheticStore,
    logger_esn: str,
) -> tuple[bytes, int, list[str]]:
    """Adapt existing sgcc.yaml / sgcc_trd.yaml when no new North Excel was supplied."""
    header, old_devices = _parse_sgcc_yaml(existing_yaml)
    old_syn_yx = {
        addr: row.get("remark", "")
        for addr, row in synthetic.rows.get("遥信", {}).items()
    }
    old_syn_yc = {
        addr: row.get("remark", "")
        for addr, row in synthetic.rows.get("遥测", {}).items()
    }

    # Build lookup from old internal addr -> (signal_name, unit, gain)
    old_dev_point_by_addr: dict[int, tuple[int, str, str, Decimal]] = {}
    for old_dev_id, tag in old_south_by_id.items():
        tbl = int(tag.findtext("Table") or "0")
        m_old = old_models_by_table.get(tbl)
        start = int(tag.findtext("StartAddress") or "0")
        if m_old and start > 0:
            for tid, pt in m_old.points.items():
                old_dev_point_by_addr[start + tid - 1] = (old_dev_id, pt.name, pt.unit, pt.gain)
        alarm = int(tag.findtext("AlarmAddress") or "0")
        if alarm:
            old_dev_point_by_addr[alarm] = (old_dev_id, "设备通信中断", "", Decimal("1"))

    # Separate station tags vs per-inverter tags
    station_tags: list[dict[str, str]] = []
    inv_yx_template_start = 15
    old_inv_yc_tags: list[dict[str, str]] = []
    old_inv_yx_ioas: list[int] = []

    for dev_entry in old_devices:
        dev_id = dev_entry["deviceID"]
        if dev_id == "255":
            for t in dev_entry["tags"]:
                ioa = int(t["id"])
                addr = int(t["addr"])
                # Identify per-inverter YX mapped to 55001.. or 64800.. (#k逆变器*)
                if IOA_BASE["遥信"] <= ioa < IOA_END["遥信"]:
                    syn_rem = old_syn_yx.get(addr, "")
                    if addr >= 55001 and addr < 64000 or re.match(r"^#?\d+逆变器", syn_rem):
                        old_inv_yx_ioas.append(ioa)
                        continue
                    station_tags.append(dict(t))
                elif IOA_BASE["遥测"] <= ioa < IOA_END["遥测"]:
                    syn_rem = norm_signal(old_syn_yc.get(addr, ""))
                    old_expr = synthetic.rows["遥测"].get(addr, {}).get("expression", "")
                    inferred_u = (
                        "MW"
                        if ("*" in old_expr and "0.001" in old_expr)
                        else ("kV" if "电压" in syn_rem else "")
                    )
                    st_expr = _station_synthetic_expr(
                        syn_rem,
                        inferred_u,
                        south_by_order,
                        models_by_order,
                    )
                    if st_expr is not None:
                        syn_addr = synthetic.bind("遥测", syn_rem, st_expr[0], preferred_addr=addr)
                        new_t = dict(t)
                        new_t["addr"] = str(syn_addr)
                        station_tags.append(new_t)
                    else:
                        station_tags.append(dict(t))
                else:
                    station_tags.append(dict(t))
        else:
            old_inv_yc_tags.extend(dev_entry["tags"])

    if old_inv_yx_ioas:
        inv_yx_template_start = min(old_inv_yx_ioas)
    elif station_tags:
        yx_station_ioas = [int(t["id"]) for t in station_tags if 1 <= int(t["id"]) < 16385]
        inv_yx_template_start = (max(yx_station_ioas) + 1) if yx_station_ioas else 15

    # Determine per-inverter YC base IOA from first old inverter
    yc_start_ioa = 16405
    if old_inv_yc_tags:
        yc_start_ioa = min(int(t["id"]) for t in old_inv_yc_tags)

    new_mapping: dict[int, list[dict[str, str]]] = {255: list(station_tags)}
    notes: list[str] = []

    # 1. Per-inverter YX (3 points per inverter: 开关机状态, 通讯状态, 故障状态)
    yx_cursor = inv_yx_template_start
    for order in sorted(south_by_order):
        dev_tag = south_by_order[order]
        model = models_by_order[order]
        start = int(dev_tag.findtext("StartAddress") or "1")
        alarm = int(dev_tag.findtext("AlarmAddress") or "55001")
        exprs = model.status_expressions(start, alarm)
        for label, remark_suffix in (
            ("开关机状态", "开关机状态"),
            ("通讯状态", "通讯状态"),
            ("故障状态", "故障状态"),
        ):
            expr = exprs.get(label)
            if expr:
                syn_addr = synthetic.bind("遥信", f"#{order}逆变器{remark_suffix}", expr)
                gain = "1"
            else:
                syn_addr = alarm
                gain = "-1" if label == "通讯状态" else "1"
            new_mapping[255].append(
                {
                    "id": str(yx_cursor),
                    "addr": str(syn_addr),
                    "type": "1",
                    "offset": "",
                    "gain": gain,
                    "deadbandType": "0",
                    "deadbandValue": "0",
                }
            )
            yx_cursor += 1

    # 2. Per-inverter YC (10 standard metrics per inverter: Ua,Ub,Uc,Ia,Ib,Ic,P,Q,E_day,E_total)
    yc_cursor = yc_start_ioa
    for order in sorted(south_by_order):
        dev_tag = south_by_order[order]
        dev_id = int(dev_tag.attrib["id"])
        model = models_by_order[order]
        new_mapping.setdefault(dev_id, [])
        for m_key, _label, unit_want, deadband in DEFAULT_STANDARD_YC_METRICS:
            addr, south_gain = _device_metric_addr_and_gain(dev_tag, model, m_key)
            yaml_gain = south_gain * Decimal("1000") if unit_want == "kV" else south_gain
            new_mapping[dev_id].append(
                {
                    "id": str(yc_cursor),
                    "addr": str(addr),
                    "type": "1",
                    "offset": "",
                    "gain": _fmt_decimal_str(yaml_gain),
                    "deadbandType": "0",
                    "deadbandValue": deadband,
                }
            )
            yc_cursor += 1

    # Also update all active station synthetic YC formulas (64900..) for the new inverter set
    for s_addr, s_row in list(synthetic.rows.get("遥测", {}).items()):
        if s_row.get("is_used") != "1":
            continue
        syn_rem = norm_signal(s_row.get("remark", ""))
        expr_old = s_row.get("expression", "")
        inferred_unit = (
            "MW"
            if ("*" in expr_old and "0.001" in expr_old)
            else ("kV" if "电压" in syn_rem else "")
        )
        st_expr = _station_synthetic_expr(syn_rem, inferred_unit, south_by_order, models_by_order)
        if st_expr is not None:
            synthetic.bind("遥测", syn_rem, st_expr[0], preferred_addr=s_addr)

    rendered = _render_sgcc_yaml(header, new_mapping, logger_esn, south_by_order)
    total_pts = sum(len(v) for v in new_mapping.values())
    return rendered, total_pts, notes


# ---------------------------------------------------------------------------
# Group Control Algorithm (algo_yaml/XN.yaml + XN-algo.yaml + {esn}_algo_config.*)
# ---------------------------------------------------------------------------


def _check_writable_algo_points(model: SouthModel) -> None:
    """Reject models where control points only exist as read-only telemetry (Type=1/2)."""
    for ctrl_key, label in (
        ("ctrl_p", "有功控制(PCtrl)"),
        ("ctrl_q", "无功控制(QCtrl)"),
        ("ctrl_switch", "开关机控制(Switch)"),
    ):
        writable = model.resolve_metric(ctrl_key)
        if writable is not None:
            if writable.type_code not in {"4", "5", "7"}:
                raise ValueError(
                    f"型号 {model.source_name} 的 {label} 匹配到非可写点位 "
                    f"(Type={writable.type_code})，已阻止绑定"
                )
            continue
        if ctrl_key == "ctrl_p" and model.resolve_metric("ctrl_p_pct") is not None:
            continue
        patterns = {norm_signal(p).casefold() for p in _WRITE_PATTERNS[ctrl_key][0]}
        for pt in model.points.values():
            if pt.type_code not in {"1", "2"}:
                continue
            cleaned = re.sub(r"[（(]遥测[)）]", "", norm_signal(pt.name)).strip().casefold()
            if cleaned in patterns:
                raise ValueError(
                    f"型号 {model.source_name} 的 {label}（{pt.name}）仅配置为只读遥测 "
                    f"(Type={pt.type_code})，缺少可写遥调/遥控点 (Type=7/4/5)，已阻止误绑到群调算法"
                )


def _build_algo_files(
    *,
    read_fn: Any,
    tar_index_map: dict[str, tarfile.TarInfo],
    logger_esn: str,
    plan: DevicePlan,
    south_by_order: dict[int, ET.Element],
    models_by_order: dict[int, SouthModel],
) -> tuple[dict[str, bytes], float, float]:
    """Generate XN.yaml, XN-algo.yaml, and nested {esn}_algo_config.* when present/requested."""
    xn_old = read_fn("algo_yaml/XN.yaml")
    xn_text = _decode_text(xn_old) if xn_old else ""

    def _pick(key: str, default: str) -> str:
        m = re.search(rf"(?m)^\s+{key}:\s*'?([^\n']+)'?\s*$", xn_text)
        return m.group(1).strip() if m else default

    algo_type = _pick("AlgorithmType", "125")
    version = _pick("Version", "V1")
    algo_switch = _pick("AlgoSwitch", "1")
    startup_item = _pick("AlgoStartupItem", "125")
    ctrl_enable = _pick("AlgoCtrlEnable", "0")
    algo_cycle = _pick("AlgoCycle", "1")
    device_cycle = _pick("DeviceCycle", "10")

    ratio = Decimal(plan.algo.apparent_power_ratio)
    pf_str = plan.algo.power_factor

    xn_lines = [
        "Algorithm:",
        f"    AlgorithmType: '{algo_type}'",
        f"    Version: {version}",
        f"    AlgoSwitch: '{algo_switch}'",
        f"    AlgoStartupItem: '{startup_item}'",
        f"    AlgoCtrlEnable: '{ctrl_enable}'",
        f"    AlgoCycle: '{algo_cycle}'",
        f"    DeviceCycle: '{device_cycle}'",
        "    Device:",
    ]

    algo_lines = [
        "Algorithm:",
        f"    AlgorithmType: '{algo_type}'",
        f"    Version: {version}",
        "    Device:",
    ]

    total_cap_kw = Decimal("0")
    total_app_kva = Decimal("0")

    for idx, dev in enumerate(plan.devices):
        algo_dev_id = str(4 + idx)
        algo_esn = f"{dev.name}_{algo_dev_id}"
        cap = Decimal(str(dev.power_kw)) if dev.power_kw else Decimal("100")
        app_pwr = cap * ratio
        total_cap_kw += cap
        total_app_kva += app_pwr
        cap_s = _fmt_decimal_str(cap)
        app_s = _fmt_decimal_str(app_pwr)

        param_str = (
            f"{{Capacity: '{cap_s}', ApparentPower: '{app_s}', NameplatePowerFactor: '{pf_str}'}}"
        )
        xn_lines += [
            f"    -   DeviceID: '{algo_dev_id}'",
            f"        Name: {dev.name}",
            f"        ESN: {algo_esn}",
            "        DeviceType: NB",
            f"        Parameter: {param_str}",
            "        DeviceRelation: {}",
        ]

        tag_el = south_by_order[dev.order]
        model = models_by_order[dev.order]
        _check_writable_algo_points(model)
        start = int(tag_el.findtext("StartAddress") or "1")

        def _fmt_pt(
            metric_key: str,
            *,
            writable_only: bool = False,
            _model: SouthModel = model,
            _start: int = start,
        ) -> str:
            pt = _model.resolve_metric(metric_key)
            if pt is None:
                return "['0', '0', '0', '0', '0']"
            if writable_only and pt.type_code not in {"4", "5", "7"}:
                return "['0', '0', '0', '0', '0']"
            addr = _start + pt.tag_id - 1
            return (
                f"['{addr}', '{float(pt.gain)}', '{pt.type_code}', "
                f"'{pt.offset}', '{pt.persistence}']"
            )

        p_ctrl = _fmt_pt("ctrl_p", writable_only=True)
        if p_ctrl == "['0', '0', '0', '0', '0']":
            p_ctrl = _fmt_pt("ctrl_p_pct", writable_only=True)

        algo_lines += [
            f"    -   DeviceID: '{algo_dev_id}'",
            f"        Name: {dev.name}",
            f"        ESN: {algo_esn}",
            "        DeviceType: NB",
            "        DataSrc:",
            f"            State: {_fmt_pt('state')}",
            f"            P: {_fmt_pt('p')}",
            f"            Q: {_fmt_pt('q')}",
            f"            Cos: {_fmt_pt('pf')}",
            f"            PCtrlFeedback: {_fmt_pt('p_feedback')}",
            "            QueryPreset1: ['0', '0', '0', '0', '0']",
            "            QueryPreset2: ['0', '0', '0', '0', '0']",
            "            QueryPreset3: ['0', '0', '0', '0', '0']",
            "            QueryPreset4: ['0', '0', '0', '0', '0']",
            "            QueryPreset5: ['0', '0', '0', '0', '0']",
            f"            DailyPowerGeneration: {_fmt_pt('e_day')}",
            f"            QueryPowerSwitch: {_fmt_pt('p_switch_read')}",
            "        DataOpt:",
            f"            Switch: {_fmt_pt('ctrl_switch', writable_only=True)}",
            f"            PCtrl: {p_ctrl}",
            f"            QCtrl: {_fmt_pt('ctrl_q', writable_only=True)}",
            "            CosCtrl: ['0', '0', '0', '0', '0']",
            "            SetPreset1: ['0', '0', '0', '0', '0']",
            "            SetPreset2: ['0', '0', '0', '0', '0']",
            "            SetPreset3: ['0', '0', '0', '0', '0']",
            "            SetPreset4: ['0', '0', '0', '0', '0']",
            "            SetPreset5: ['0', '0', '0', '0', '0']",
            "            PCtrlPercent: ['0', '0', '0', '0', '0']",
            "            PowerSwitch: ['0', '0', '0', '0', '0']",
        ]

    xn_bytes = ("\n".join(xn_lines) + "\n").encode("utf-8")
    algo_bytes = ("\n".join(algo_lines) + "\n").encode("utf-8")
    changes: dict[str, bytes] = {
        "backup/algo_yaml/XN.yaml": xn_bytes,
        "backup/algo_yaml/XN-algo.yaml": algo_bytes,
    }
    cfg_yaml_path = f"backup/algo_yaml/{logger_esn}_algo_config.yaml"
    cfg_tar_path = f"backup/algo_yaml/{logger_esn}_algo_config.tar.gz"
    if cfg_yaml_path in tar_index_map or plan.algo.update_algo:
        changes[cfg_yaml_path] = xn_bytes
    if cfg_tar_path in tar_index_map or plan.algo.update_algo:
        changes[cfg_tar_path] = _repack_single_file_targz(
            read_fn(cfg_tar_path), f"{logger_esn}_algo_config.yaml", xn_bytes
        )
    return changes, float(total_cap_kw), float(total_app_kva)


# ---------------------------------------------------------------------------
# Public orchestrator
# ---------------------------------------------------------------------------


def _update_logger_south_info(
    logger_xml: bytes, south_root: ET.Element, models_by_order: dict[int, SouthModel]
) -> bytes:
    """Update <SouthInfo> counts inside logger_device.xml, keeping LoggerInfo intact."""
    text = _decode_text(logger_xml)
    num_devs = len(south_root.findall("Tag"))
    type_num = len({m.sha256 for m in models_by_order.values()})
    counts = Counter()
    for order_idx, _ in enumerate(south_root.findall("Tag"), 1):
        model = models_by_order.get(order_idx)
        if model:
            for pt in model.points.values():
                counts[pt.type_code] += 1
    yx = counts["2"] + counts["3"] + counts["9"] + counts["13"] + num_devs
    yc = counts["1"]
    yk = counts["4"] + counts["5"]
    sd = counts["7"]
    dd = counts["6"]
    replacement = (
        "<SouthInfo>\n"
        f"        <Number>{num_devs}</Number>\n"
        f"        <TypeNumber>{type_num}</TypeNumber>\n"
        f"        <YX>{yx}</YX>\n"
        f"        <YC>{yc}</YC>\n"
        f"        <YK>{yk}</YK>\n"
        f"        <SD>{sd}</SD>\n"
        f"        <DD>{dd}</DD>\n"
        "    </SouthInfo>"
    )
    if "<SouthInfo>" in text and "</SouthInfo>" in text:
        updated = re.sub(r"<SouthInfo>.*?</SouthInfo>", replacement, text, flags=re.S)
    else:
        updated = text.replace("</Device>", f"    {replacement}\n</Device>")
    return updated.encode("utf-8")


def _update_point_selection_query(
    raw_json: bytes | None,
    plan: DevicePlan,
    models_by_order: dict[int, SouthModel],
) -> bytes | None:
    if not raw_json:
        return None
    try:
        cfg = json.loads(_decode_text(raw_json))
    except ValueError:
        return None
    if not isinstance(cfg, dict) or not cfg.get("devices"):
        return None
    interval_id = 1
    if isinstance(cfg.get("intervals"), list) and cfg["intervals"]:
        interval_id = int(cfg["intervals"][0].get("id", 1))
    new_devices = []
    for dev in plan.devices:
        model = models_by_order[dev.order]
        regs = []
        seen_addr: set[int] = set()
        for key in ("freq", "p", "q", "pf", "p_feedback", "state", "switch_read"):
            pt = model.resolve_metric(key)
            if pt and pt.address not in seen_addr:
                seen_addr.add(pt.address)
                regs.append(
                    {"interval_id": interval_id, "regLen": pt.length, "regAddr": pt.address}
                )
        new_devices.append({"esn": dev.esn, "regList": regs})
    cfg["devices"] = new_devices
    return (json.dumps(cfg, ensure_ascii=False, indent=4) + "\n").encode("utf-8")


def _resolve_south_models(
    *,
    plan: DevicePlan,
    uploaded_models: list[SouthModel],
    backup_models: dict[int, SouthModel],
    kb_models: list[SouthModel],
    occupied_table_ids: set[int],
    prompt: str,
) -> tuple[dict[int, SouthModel], dict[str, int]]:
    single_hint = ("都用这个", "全用这个", "先用这个", "都用此")
    force_single = (
        len(uploaded_models) == 1
        and (
            any(k in unicodedata_normalize(prompt) for k in single_hint)
            or not any(d.model_hint for d in plan.devices)
            or all(
                norm_signal(d.model_hint).upper().startswith(
                    norm_signal(uploaded_models[0].name).upper()[:2]
                )
                for d in plan.devices
                if d.model_hint
            )
        )
    )
    device_models: dict[int, SouthModel] = {}
    table_numbers: dict[str, int] = {m.sha256: tid for tid, m in backup_models.items()}
    occupied = set(occupied_table_ids)

    for dev in plan.devices:
        chosen = _match_model_for_device(
            dev,
            uploaded_models=uploaded_models,
            backup_models=backup_models,
            kb_models=kb_models,
            force_single_uploaded=force_single,
        )
        device_models[dev.order] = chosen
        if chosen.sha256 not in table_numbers:
            next_tid = next(i for i in range(1, 10000) if i not in occupied)
            occupied.add(next_tid)
            table_numbers[chosen.sha256] = next_tid
    return device_models, table_numbers


def _collect_north_rows(
    north_files: list[tuple[str, bytes]],
    device_count: int,
    expand_north: bool,
) -> list[dict[str, str]]:
    all_north_rows: list[dict[str, str]] = []
    for nf_name, nf_bytes in north_files:
        if nf_name.lower().endswith(".xlsx"):
            all_north_rows.extend(
                _parse_north_excel(nf_name, nf_bytes, device_count, expand_north)
            )
        elif nf_name.lower().endswith(".csv"):
            for _, vals in _read_csv_rows(nf_bytes)[1:]:
                cols = list(vals.values())
                if len(cols) >= 2 and cols[0].isdigit():
                    ioa = int(cols[0])
                    kind = next(
                        (k for k, end in IOA_END.items() if IOA_BASE[k] <= ioa < end), None
                    )
                    if kind:
                        all_north_rows.append(
                            {
                                "kind": kind,
                                "ioa": str(ioa),
                                "name": cols[1],
                                "unit": cols[2] if len(cols) > 2 else "",
                                "deadband": cols[3] if len(cols) > 3 else "0",
                                "status": "",
                                "channel": "",
                            }
                        )
    return all_north_rows


def _build_north_outputs(
    *,
    north_files: list[tuple[str, bytes]],
    plan: DevicePlan,
    south_by_order: dict[int, ET.Element],
    models_by_order: dict[int, SouthModel],
    synthetic: SyntheticStore,
    read_fn: Any,
    tar_idx: dict[str, tarfile.TarInfo],
    base_devices: list[ET.Element],
    backup_models: dict[int, SouthModel],
    logger_esn: str,
    default_station_header: str | None = None,
) -> tuple[dict[str, bytes], dict[str, int], list[dict[str, Any]]]:
    north_changes: dict[str, bytes] = {}
    north_counts: dict[str, int] = {}
    unmatched_details: list[dict[str, Any]] = []

    if north_files:
        all_north_rows = _collect_north_rows(
            north_files, len(plan.devices), plan.expand_north_to_devices
        )
        channel_targets: dict[str, dict[int, list[dict[str, str]]]] = {
            ch: {} for ch in NORTH_CHANNELS
        }
        seen_ioas: dict[str, set[int]] = {ch: set() for ch in NORTH_CHANNELS}
        for row in all_north_rows:
            kind = row["kind"]
            ioa = int(row["ioa"])
            req_ch = row["channel"]
            targets = (req_ch,) if req_ch in NORTH_CHANNELS else tuple(NORTH_CHANNELS)
            matched = _match_north_row(
                kind=kind,
                signal_name=row["name"],
                units=row["unit"],
                status_desc=row["status"],
                south_by_order=south_by_order,
                models_by_order=models_by_order,
                synthetic=synthetic,
            )
            if matched is None:
                ch_label = req_ch if req_ch in NORTH_CHANNELS else "/".join(NORTH_CHANNELS)
                unmatched_details.append(
                    {
                        "channel": ch_label,
                        "ioa": str(ioa),
                        "signal_name": row["name"],
                        "point_type": kind,
                        "reason": (
                            "控制类点位未匹配到可写本地/南向目标点"
                            if kind in {"遥控", "遥调"}
                            else "未在南向模型或合成规则中匹配到对应点位"
                        ),
                        "is_control": kind in {"遥控", "遥调"},
                    }
                )
                continue
            dev_id, addr, yaml_gain, _ = matched
            deadband = _parse_decimal(row["deadband"], "0") if kind == "遥测" else Decimal("0")
            tag = {
                "id": str(ioa),
                "addr": str(addr),
                "type": "1",
                "offset": "",
                "gain": _fmt_decimal_str(yaml_gain),
                "deadbandType": "0",
                "deadbandValue": _fmt_decimal_str(deadband),
            }
            for ch in targets:
                if ioa in seen_ioas[ch]:
                    raise ValueError(f"{ch} 通道存在重复 104 地址：{ioa}")
                seen_ioas[ch].add(ioa)
                channel_targets[ch].setdefault(dev_id, []).append(tag)

        for ch, fname in NORTH_CHANNELS.items():
            orig_yaml = read_fn(fname)
            if orig_yaml and channel_targets[ch]:
                header, _ = _parse_sgcc_yaml(orig_yaml)
                north_changes[f"backup/{fname}"] = _render_sgcc_yaml(
                    header, channel_targets[ch], logger_esn, south_by_order
                )
                north_counts[ch] = sum(len(v) for v in channel_targets[ch].values())
            elif default_station_header and ch == "sub" and channel_targets[ch]:
                north_changes[f"backup/{fname}"] = _render_sgcc_yaml(
                    default_station_header, channel_targets[ch], logger_esn, south_by_order
                )
                north_counts[ch] = sum(len(v) for v in channel_targets[ch].values())
    elif base_devices:
        old_south_by_id = {
            int(t.attrib["id"]): t for t in base_devices if t.attrib.get("id", "").isdigit()
        }
        for ch, fname in NORTH_CHANNELS.items():
            orig_yaml = read_fn(fname)
            if orig_yaml:
                adapted_bytes, count, adapt_notes = _adapt_backup_north(
                    existing_yaml=orig_yaml,
                    south_by_order=south_by_order,
                    models_by_order=models_by_order,
                    old_models_by_table=backup_models,
                    old_south_by_id=old_south_by_id,
                    synthetic=synthetic,
                    logger_esn=logger_esn,
                )
                north_changes[f"backup/{fname}"] = adapted_bytes
                north_counts[ch] = count
                for note in adapt_notes:
                    unmatched_details.append(
                        {
                            "channel": ch,
                            "ioa": "",
                            "signal_name": note,
                            "point_type": "未知",
                            "reason": "底包沿用适配时未匹配到对应源点",
                            "is_control": False,
                        }
                    )
    return north_changes, north_counts, unmatched_details


def _format_unmatched_markdown(
    unmatched_details: list[dict[str, Any]],
    *,
    blocked_for_formal: bool,
) -> str:
    header = (
        "**正式还原包已阻断生成**（存在未匹配北向点位，未写入任何正式包制品）："
        if blocked_for_formal
        else "- **已跳过的非控制类未匹配点清单（联调包）**："
    )
    lines = [header, ""]
    for item in unmatched_details[:30]:
        ioa_part = f"IOA `{item['ioa']}` " if item.get("ioa") else ""
        lines.append(
            f"- [{item['channel']}] {ioa_part}**{item['signal_name']}** "
            f"（{item['point_type']}）：{item['reason']}"
        )
    if len(unmatched_details) > 30:
        lines.append(f"- …… 其余 {len(unmatched_details) - 30} 项已省略")
    if blocked_for_formal:
        lines += [
            "",
            "**下一步处理方式（二选一）**：",
            "1. 补充或修正南/北向点表及设备映射后重新发送，校验通过后生成 **OAM 正式还原包**；",
            "2. 若确认这些遥测/遥信缺项可先跳过用于现场测试，"
            "请回复 **「确认跳过以上缺项生成联调包」**。",
        ]
    return "\n".join(lines)


def build_oam_package(
    *,
    base_backup_name: str,
    base_backup_bytes: bytes,
    plan: DevicePlan,
    uploaded_models: list[SouthModel],
    kb_models: list[SouthModel],
    north_files: list[tuple[str, bytes]],
    prompt: str = "",
    delivery_mode: str = "oam_formal",
    allow_debug_skip: bool = False,
    expected_unmatched_sig: str | None = None,
) -> BuildOamResult:
    """Update a SmartLogger E OAM backup .tar.gz end-to-end with formal/debug gates."""
    with tarfile.open(fileobj=io.BytesIO(base_backup_bytes), mode="r:gz") as base_tar:
        tar_idx = index_oam_tar(base_tar)

        def read_fn(rel: str) -> bytes | None:
            return _read_tar_member(base_tar, tar_idx, rel)

        logger_xml = read_fn("device/logger_device.xml")
        old_south_xml = read_fn("device/south_device.xml")
        if not logger_xml or not old_south_xml:
            raise ValueError("底包缺少 device/logger_device.xml 或 device/south_device.xml")

        logger_root = ET.fromstring(logger_xml)
        logger_esn = (logger_root.findtext(".//ESN") or "").strip()
        if not logger_esn:
            raise ValueError("底包 logger_device.xml 缺少数采器 ESN")
        base_devices = ET.fromstring(old_south_xml).findall("Tag")

        # Load existing point_source models from base backup
        backup_models: dict[int, SouthModel] = {}
        occupied_table_ids: set[int] = set()
        for entry in tar_idx:
            m_xml = re.fullmatch(r"backup/point/(\d+)\.xml", entry)
            if m_xml:
                tid = int(m_xml.group(1))
                occupied_table_ids.add(tid)
                for src_cand in (f"point_source/{tid}#.xlsx", f"point_source/{tid}.xlsx"):
                    src_data = read_fn(src_cand)
                    if src_data:
                        try:
                            backup_models[tid] = compile_south_model(Path(src_cand).name, src_data)
                        except Exception:
                            pass
                        break

        use_hash_source = any(
            re.fullmatch(r"backup/point_source/\d+#\.xlsx", k) for k in tar_idx
        ) or ("1.6.2" in _decode_text(logger_xml))

        device_models, table_numbers = _resolve_south_models(
            plan=plan,
            uploaded_models=uploaded_models,
            backup_models=backup_models,
            kb_models=kb_models,
            occupied_table_ids=occupied_table_ids,
            prompt=prompt,
        )
        same_table_ids: set[int] = set(backup_models.keys())

        south_root, south_by_order, models_by_order = _configure_south(
            plan=plan,
            device_models=device_models,
            table_numbers=table_numbers,
            base_devices=base_devices,
            same_table_ids=same_table_ids,
        )
        new_south_xml = _xml_bytes(south_root)
        changes: dict[str, bytes] = {
            "backup/device/south_device.xml": new_south_xml,
            "backup/device/logger_device.xml": _update_logger_south_info(
                logger_xml, south_root, models_by_order
            ),
        }

        dev_list_xml = f"backup/device/{logger_esn}_device_list.xml"
        dev_list_tar = f"backup/device/{logger_esn}_device_list.tar.gz"
        if dev_list_xml in tar_idx:
            changes[dev_list_xml] = new_south_xml
        if dev_list_tar in tar_idx:
            changes[dev_list_tar] = _repack_single_file_targz(
                read_fn(dev_list_tar), f"{logger_esn}_device_list.xml", new_south_xml
            )

        updated_query = _update_point_selection_query(
            read_fn("device/PointSelectionQueryConfig.json"), plan, models_by_order
        )
        if updated_query is not None:
            changes["backup/device/PointSelectionQueryConfig.json"] = updated_query

        used_models_by_tid: dict[int, SouthModel] = {}
        for m in models_by_order.values():
            used_models_by_tid[table_numbers[m.sha256]] = m
        for tid, m in sorted(used_models_by_tid.items()):
            changes[f"backup/point/{tid}.xml"] = m.xml_bytes
            src_name = f"{tid}#.xlsx" if use_hash_source else f"{tid}.xlsx"
            changes[f"backup/point_source/{src_name}"] = m.xlsx_bytes

        # Validate writable control points up front when algo is active/requested
        if "backup/algo_yaml/XN.yaml" in tar_idx or plan.algo.update_algo:
            for m in models_by_order.values():
                _check_writable_algo_points(m)

        # Synthetic + Northbound channels
        synthetic = SyntheticStore(read_fn)
        synthetic.clear_dynamic_inverter_yx()
        north_changes, north_counts, unmatched_details = _build_north_outputs(
            north_files=north_files,
            plan=plan,
            south_by_order=south_by_order,
            models_by_order=models_by_order,
            synthetic=synthetic,
            read_fn=read_fn,
            tar_idx=tar_idx,
            base_devices=base_devices,
            backup_models=backup_models,
            logger_esn=logger_esn,
        )
        changes.update(north_changes)
        changes.update(synthetic.changes())

        # Group Control Algorithm (algo_yaml) — always validate writable Type=7 points first
        algo_cap_kw = 0.0
        algo_app_kva = 0.0
        if "backup/algo_yaml/XN.yaml" in tar_idx or plan.algo.update_algo:
            algo_changes, algo_cap_kw, algo_app_kva = _build_algo_files(
                read_fn=read_fn,
                tar_index_map=tar_idx,
                logger_esn=logger_esn,
                plan=plan,
                south_by_order=south_by_order,
                models_by_order=models_by_order,
            )
            changes.update(algo_changes)

    control_unmatched = [u for u in unmatched_details if u.get("is_control")]
    if control_unmatched:
        preview = "、".join(
            f"IOA {u['ioa']} {u['signal_name']}（{u['point_type']}）" for u in control_unmatched[:6]
        )
        raise ValueError(f"存在控制类未匹配点位，正式包和联调包均已阻断：{preview}")

    sig = unmatched_signature(unmatched_details) if unmatched_details else ""
    model_counts = Counter(m.source_name for m in models_by_order.values())
    if unmatched_details:
        debug_confirmed = (
            delivery_mode == "oam_debug"
            and allow_debug_skip
            and (expected_unmatched_sig is None or expected_unmatched_sig == sig)
        )
        if not debug_confirmed:
            summary = {
                "delivery_type": "oam_formal",
                "logger_esn": logger_esn,
                "south_devices": len(plan.devices),
                "models": dict(model_counts),
                "north_counts": north_counts,
                "total_capacity_kw": algo_cap_kw,
                "unmapped_count": len(unmatched_details),
                "unmatched_signature": sig,
            }
            return BuildOamResult(
                filename="",
                tar_bytes=b"",
                reply_markdown=_format_unmatched_markdown(
                    unmatched_details, blocked_for_formal=True
                ),
                summary=summary,
                plan=plan,
                delivery_type="oam_formal",
                blocked=True,
                unmatched_details=unmatched_details,
                unmatched_signature=sig,
            )

    actual_delivery = "oam_debug" if unmatched_details else "oam_formal"
    out_bytes = write_and_verify_oam_tar(base_backup_bytes, changes)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = re.sub(r"\.tar\.gz$|\.tgz$", "", Path(base_backup_name).name, flags=re.I)
    tag_label = "OAM_联调" if actual_delivery == "oam_debug" else "OAM"
    out_filename = f"{stem}_{len(plan.devices)}台_{tag_label}_{ts}.tar.gz"

    model_summary = "、".join(f"{name} × {cnt}台" for name, cnt in model_counts.items())
    north_desc = (
        "、".join(f"{ch} {cnt} 点" for ch, cnt in north_counts.items())
        if north_counts
        else "未更新（底包未启用北向通道）"
    )
    north_src = "依据上传北向点表重映射" if north_files else "沿用站级点并更新逆变器与合成公式"
    addr_range = f"{plan.devices[0].address}–{plan.devices[-1].address}"
    title_prefix = "【OAM 联调包】" if actual_delivery == "oam_debug" else "【OAM 正式还原包】"
    size_kb = len(out_bytes) / 1024
    lines = [
        f"{title_prefix}已生成并完成离线回读校验：**{out_filename}**（{size_kb:.1f} KB）。",
        "",
        f"- **数采器 ESN**：`{logger_esn}`（原证书与标识配置已原样保留）",
        f"- **南向设备**：共 **{len(plan.devices)} 台**（{model_summary}），"
        f"通讯地址 `{addr_range}`",
        f"- **北向通道**：{north_desc}（{north_src}）",
    ]
    if algo_cap_kw > 0:
        lines.append(
            f"- **群调群控算法**：已更新 {len(plan.devices)} 台单机读写关联与参数（总容量 "
            f"**{algo_cap_kw:g} kW**，视在功率 **{algo_app_kva:g} kVA**，"
            f"铭牌功率因数 **{plan.algo.power_factor}**）"
        )
    if plan.notes:
        lines.append("- **默认值说明**：" + " ".join(plan.notes))
    if unmatched_details:
        lines.append("")
        lines.append(_format_unmatched_markdown(unmatched_details, blocked_for_formal=False))
    lines.append(
        "- **离线校验边界**：已完成包结构、证书软链、地址区间和可写控制点静态回读；"
        "导入实机后仍需现场核对通讯、遥信极性与主站 AGC/AVC 遥调回执。"
    )

    summary = {
        "delivery_type": actual_delivery,
        "label": "OAM 联调包" if actual_delivery == "oam_debug" else "OAM 正式还原包",
        "logger_esn": logger_esn,
        "south_devices": len(plan.devices),
        "models": dict(model_counts),
        "north_counts": north_counts,
        "total_capacity_kw": algo_cap_kw,
        "unmapped_count": len(unmatched_details),
        "unmatched_signature": sig,
    }
    return BuildOamResult(
        filename=out_filename,
        tar_bytes=out_bytes,
        reply_markdown="\n".join(lines),
        summary=summary,
        plan=plan,
        delivery_type=actual_delivery,
        blocked=False,
        unmatched_details=unmatched_details,
        unmatched_signature=sig,
    )


def build_point_pack_zip(
    *,
    plan: DevicePlan,
    uploaded_models: list[SouthModel],
    kb_models: list[SouthModel],
    north_files: list[tuple[str, bytes]],
    prompt: str = "",
) -> BuildOamResult:
    """Build a verified Point Pack ZIP when no target OAM backup .tar.gz is available."""
    device_models, table_numbers = _resolve_south_models(
        plan=plan,
        uploaded_models=uploaded_models,
        backup_models={},
        kb_models=kb_models,
        occupied_table_ids=set(),
        prompt=prompt,
    )
    south_root, south_by_order, models_by_order = _configure_south(
        plan=plan,
        device_models=device_models,
        table_numbers=table_numbers,
        base_devices=[],
        same_table_ids=set(),
    )
    new_south_xml = _xml_bytes(south_root)
    files_to_zip: dict[str, bytes] = {
        "south/south_device.xml": new_south_xml,
    }
    used_models_by_tid: dict[int, SouthModel] = {}
    for m in models_by_order.values():
        used_models_by_tid[table_numbers[m.sha256]] = m
    for tid, m in sorted(used_models_by_tid.items()):
        files_to_zip[f"south/point/{tid}.xml"] = m.xml_bytes
        files_to_zip[f"south/point_source/{tid}.xlsx"] = m.xlsx_bytes

    synthetic = SyntheticStore(lambda _rel: None)
    default_header = (
        '"stations":\n'
        '-   "stationID": "1"\n'
        '    "loggerID": "POINT_PACK_ONLY"\n'
        '    "user": "pvcloud"\n'
        '    "password": "pvcloud"\n'
        '    "devices":'
    )
    north_changes, north_counts, unmatched_details = _build_north_outputs(
        north_files=north_files,
        plan=plan,
        south_by_order=south_by_order,
        models_by_order=models_by_order,
        synthetic=synthetic,
        read_fn=lambda _rel: None,
        tar_idx={},
        base_devices=[],
        backup_models={},
        logger_esn="POINT_PACK_ONLY",
        default_station_header=default_header,
    )
    for k, v in north_changes.items():
        files_to_zip[k.replace("backup/", "north/", 1)] = v
    for k, v in synthetic.changes().items():
        files_to_zip[k.replace("backup/agvc/", "synthetic/", 1)] = v

    if plan.algo.update_algo:
        for m in models_by_order.values():
            _check_writable_algo_points(m)

    model_counts = Counter(m.source_name for m in models_by_order.values())
    manifest = {
        "delivery_type": "point_pack_zip",
        "south_devices": len(plan.devices),
        "devices": [d.to_dict() for d in plan.devices],
        "models": dict(model_counts),
        "north_counts": north_counts,
        "unmapped_count": len(unmatched_details),
        "unmatched_details": unmatched_details,
        "notes": list(plan.notes),
    }
    manifest_json = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    files_to_zip["manifest.json"] = manifest_json.encode("utf-8")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_filename = f"SmartLoggerE_{len(plan.devices)}台_点表包_{ts}.zip"
    model_summary = "、".join(f"{name} × {cnt}台" for name, cnt in model_counts.items())
    north_desc = (
        "、".join(f"{ch} {cnt} 点" for ch, cnt in north_counts.items())
        if north_counts
        else "未提供北向点表（仅输出南向 XML 与型号定义）"
    )
    addr_range = f"{plan.devices[0].address}–{plan.devices[-1].address}"
    report_lines = [
        f"【数采 E 点表包 ZIP】已生成并完成离线回读校验：**{out_filename}**。",
        "",
        f"- **南向设备**：共 **{len(plan.devices)} 台**（{model_summary}），"
        f"通讯地址 `{addr_range}`",
        f"- **北向与合成**：{north_desc}",
    ]
    if plan.notes:
        report_lines.append("- **默认值说明**：" + " ".join(plan.notes))
    if unmatched_details:
        report_lines.append("")
        report_lines.append(_format_unmatched_markdown(unmatched_details, blocked_for_formal=False))
    report_lines.append(
        "- **说明**：当前为不含目标设备身份与证书的 **点表 ZIP**（适用于点表移植/核对）；"
        "如需生成可整机还原的 `.tar.gz`，请补充目标数采 E 导出的 `OAM_backup_*.tar.gz`。"
    )
    files_to_zip["verification_report.md"] = ("\n".join(report_lines) + "\n").encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, payload in files_to_zip.items():
            zf.writestr(arcname, payload)
    zip_bytes = buf.getvalue()

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as check_zf:
        if check_zf.testzip() is not None:
            raise ValueError("点表 ZIP 归档 CRC 校验失败")
        ET.fromstring(check_zf.read("south/south_device.xml"))
        json.loads(check_zf.read("manifest.json").decode("utf-8"))

    summary = {
        "delivery_type": "point_pack_zip",
        "label": "数采E 点表包 ZIP",
        "logger_esn": "",
        "south_devices": len(plan.devices),
        "models": dict(model_counts),
        "north_counts": north_counts,
        "total_capacity_kw": sum((d.power_kw or 0.0) for d in plan.devices),
        "unmapped_count": len(unmatched_details),
    }
    return BuildOamResult(
        filename=out_filename,
        tar_bytes=zip_bytes,
        reply_markdown="\n".join(report_lines),
        summary=summary,
        plan=plan,
        delivery_type="point_pack_zip",
        blocked=False,
        unmatched_details=unmatched_details,
        unmatched_signature=unmatched_signature(unmatched_details) if unmatched_details else "",
    )
