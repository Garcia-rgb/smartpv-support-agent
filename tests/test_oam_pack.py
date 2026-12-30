"""Tests for SmartLogger E (iCleanLogger) multi-vendor OAM pack builder and chat /input flow."""

from __future__ import annotations

import io
import json
import logging
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from unittest.mock import AsyncMock
from xml.sax.saxutils import escape

import pytest
from sqlalchemy import func, select

from support_agent.config import Settings, get_settings
from support_agent.main import app
from support_agent.models import (
    AuditLog,
    Message,
    OamPackageArtifact,
    OamSessionContext,
    UserAccount,
)
from support_agent.services.auth import hash_password
from support_agent.services.business_skills import instructions, select_skill
from support_agent.services.llm import OpenAICompatibleClient
from support_agent.services.oam_models import compile_south_model
from support_agent.services.oam_pack import validate_south_intervals


def _make_xlsx(sheets: list[tuple[str, list[list[object]]]]) -> bytes:
    """Create a valid minimal .xlsx workbook in memory without external dependencies."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        ct_overrides = "\n".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="'
            'application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="'
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            f"{ct_overrides}</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
            '2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        sheet_tags = []
        rel_tags = []
        for idx, (name, rows) in enumerate(sheets, 1):
            sheet_tags.append(
                f'<sheet name="{escape(name)}" sheetId="{idx}" r:id="rId{idx}"/>'
            )
            rel_tags.append(
                f'<Relationship Id="rId{idx}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
                f'worksheet" Target="worksheets/sheet{idx}.xml"/>'
            )
            row_xml = []
            for r_num, vals in enumerate(rows, 1):
                cells = []
                for c_idx, val in enumerate(vals):
                    if val is None or str(val) == "":
                        continue
                    col = _col_name(c_idx)
                    txt = escape(str(val))
                    cells.append(f'<c r="{col}{r_num}" t="inlineStr"><is><t>{txt}</t></is></c>')
                if cells:
                    row_xml.append(f'<row r="{r_num}">{"".join(cells)}</row>')
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>',
            )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(sheet_tags)}</sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(rel_tags)}</Relationships>',
        )
    return buf.getvalue()


def _col_name(zero_based: int) -> str:
    n = zero_based + 1
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _pt(
    name: str,
    fn: str,
    dt: str,
    unit: str,
    gain: str,
    addr: str,
    ln: str = "1",
    per: str = "1",
    *,
    alias: str = "",
    bit: str = "N/A",
) -> list[str]:
    has_alias = "是" if alias else "否"
    return [
        name, fn, dt, unit, gain, addr, ln, per, "N/A", "0.0", has_alias, alias or "N/A", bit
    ]


def _sungrow_model_xlsx() -> bytes:
    """Create a realistic Sungrow-style MODBUS telemetry-alarm model workbook."""
    version_rows = [
        [
            "设备类型", "设备型号", "协议类型", "接口协议版本",
            "协议版本号", "厂商名称", "是否为遥测告警",
        ],
        ["组串式逆变器", "SG100-150K系列", "MODBUS", "1.1.29", "V1.1.29", "阳光电源", "1"],
    ]
    info_headers = [
        "信号名称", "功能类型", "数据类型", "单位", "增益", "地址",
        "寄存器个数", "是否持久化", "备注信息", "偏移量", "是否有别名", "别名", "BIT",
    ]
    info_rows = [
        info_headers,
        _pt("当日发电量", "遥测", "UINT16", "kWh", "10.0", "35002", "1", "1", alias="当日发电量"),
        _pt("总发电量", "遥测", "UINT32", "kWh", "1.0", "35003", "2", "1", alias="总发电量"),
        _pt("A相电压", "遥测", "UINT16", "V", "10.0", "35015", "1", "1", alias="A相电压"),
        _pt("B相电压", "遥测", "UINT16", "V", "10.0", "35016", "1", "1", alias="B相电压"),
        _pt("C相电压", "遥测", "UINT16", "V", "10.0", "35017", "1", "1", alias="C相电压"),
        _pt("A相电流", "遥测", "INT16", "A", "10.0", "35018", "1", "1", alias="A相电流"),
        _pt("B相电流", "遥测", "INT16", "A", "10.0", "35019", "1", "1", alias="B相电流"),
        _pt("C相电流", "遥测", "INT16", "A", "10.0", "35020", "1", "1", alias="C相电流"),
        _pt("总有功功率", "遥测", "UINT32", "kW", "1000.0", "35021", "2", "1", alias="总有功功率"),
        _pt("无功功率值", "遥测", "INT32", "kVar", "1000.0", "35023", "2", "1", alias="无功功率值"),
        _pt("功率因数", "遥测", "INT16", "N/A", "1000.0", "35025", "1", "1", alias="功率因数"),
        _pt("电网频率", "遥测", "UINT16", "Hz", "10.0", "35026", "1", "1", alias="电网频率"),
        _pt(
            "设备工作状态", "遥测", "UINT16", "N/A", "1.0", "35027", "1", "0", alias="设备工作状态"
        ),
        _pt("限功率实际值(遥测)", "遥测", "UINT32", "kW", "10.0", "45038", "2", "0"),
        _pt("开关机(遥测)", "遥测", "UINT16", "N/A", "1.0", "45005", "1", "0"),
        _pt("开/关机", "遥调", "UINT16", "N/A", "1.0", "45005", "1", "0"),
        _pt("限功率实际值", "遥调", "UINT32", "kW", "10.0", "45038", "2", "0"),
        _pt("限无功实际值", "遥调", "INT32", "kVar", "10.0", "45040", "2", "0"),
    ]
    alarm_rows = [
        [
            "父告警名称", "子告警名称", "告警ID", "原因ID",
            "告警级别", "告警类型", "寄存器地址", "bit位",
        ],
        ["设备通信中断", "设备通信中断", "65534", "1", "重要", "自检", "65534", "N/A"],
        ["故障停机", "故障停机", "100", "21760", "严重", "自检", "35027", "N/A"],
        ["电网过压", "电网过压", "101", "2", "重要", "故障", "35044", "N/A"],
    ]
    return _make_xlsx(
        [
            ("SG100-150K系列版本", version_rows),
            ("SG100-150K系列信息点表", info_rows),
            ("SG100-150K系列告警点表", alarm_rows),
        ]
    )


def _huawei_model_xlsx(version: str = "5.0") -> bytes:
    """Create a realistic Huawei-style HWMODBUS bit-alarm model workbook."""
    version_rows = [
        [
            "设备类型", "设备型号", "协议类型", "接口协议版本",
            "协议版本号", "厂商名称", "是否为遥测告警",
        ],
        ["组串式逆变器", "SUN2000", "HWMODBUS", version, f"V{version}", "华为", "0"],
    ]
    info_headers = [
        "信号名称", "功能类型", "数据类型", "单位", "增益", "地址",
        "寄存器个数", "是否持久化", "备注信息", "偏移量", "是否有别名", "别名", "BIT",
    ]
    info_rows = [
        info_headers,
        _pt("A相电压", "遥测", "UINT16", "V", "10.0", "32069", "1", "1"),
        _pt("B相电压", "遥测", "UINT16", "V", "10.0", "32070", "1", "1"),
        _pt("C相电压", "遥测", "UINT16", "V", "10.0", "32071", "1", "1"),
        _pt("A相电流", "遥测", "INT32", "A", "1000.0", "32072", "2", "1"),
        _pt("B相电流", "遥测", "INT32", "A", "1000.0", "32074", "2", "1"),
        _pt("C相电流", "遥测", "INT32", "A", "1000.0", "32076", "2", "1"),
        _pt("有功功率", "遥测", "INT32", "kW", "1000.0", "32080", "2", "1"),
        _pt("无功功率", "遥测", "INT32", "kVar", "1000.0", "32082", "2", "1"),
        _pt("功率因数", "遥测", "INT16", "N/A", "1000.0", "32084", "1", "1"),
        _pt("电网频率", "遥测", "UINT16", "Hz", "100.0", "32085", "1", "1"),
        _pt("设备状态", "遥测", "UINT16", "N/A", "1.0", "32089", "1", "0"),
        _pt("总发电量", "遥测", "UINT32", "kWh", "100.0", "32106", "2", "1"),
        _pt("日发电量", "遥测", "UINT32", "kWh", "100.0", "32114", "2", "1"),
        _pt(
            "【电网调度接口】有功功率固定值降额",
            "遥调",
            "UINT32",
            "kW",
            "10.0",
            "40120",
            "2",
            "0",
        ),
        _pt("【电网调度接口】无功功率补偿", "遥调", "INT32", "kVar", "10.0", "40122", "2", "0"),
        _pt("开机", "单点遥控", "BIT", "N/A", "1.0", "40200", "1", "0", bit="0"),
    ]
    alarm_rows = [
        [
            "父告警名称", "子告警名称", "告警ID", "原因ID",
            "告警级别", "告警类型", "寄存器地址", "bit位",
        ],
        ["设备通信中断", "设备通信中断", "65534", "1", "严重", "告警", "65534", "N/A"],
        ["待机", "待机", "32000", "1", "次要", "告警", "32000", "N/A"],
        ["组串电压高", "组串电压高", "2001", "0", "重要", "告警", "32008", "0x00"],
    ]
    return _make_xlsx(
        [
            ("SUN2000_5.0版本", version_rows),
            ("SUN2000_5.0信息点表", info_rows),
            ("SUN2000_5.0告警点表", alarm_rows),
        ]
    )


def _chuzhou_north_2dev_xlsx() -> bytes:
    """Create a 4-sheet Chuzhou-style North Excel with shifted column A group labels."""
    yc_rows = [
        ["", "遥测数据点表"],
        ["", "点号", "信号名称", "单位", "死区值", "频率"],
        ["全站级", "0", "A相电压", "kV", "0.001", "5s/次"],
        ["", "1", "B相电压", "kV", "0.001", "5s/次"],
        ["", "2", "C相电压", "kV", "0.001", "5s/次"],
        ["", "6", "全站有功功率", "MW", "1e-5", "5s/次"],
        ["", "16", "系统可增有功", "kW", "0.00001", "5s/次"],
        ["#1逆变器", "20", "#1逆变器A相电压", "kV", "0.001", "5s/次"],
        ["", "26", "#1逆变器有功功率", "MW", "0.00001", "5s/次"],
        ["#2逆变器", "30", "#2逆变器A相电压", "kV", "0.001", "5s/次"],
        ["", "36", "#2逆变器有功功率", "MW", "0.00001", "5s/次"],
    ]
    yx_rows = [
        ["", "遥信数据点表"],
        ["", "点号", "信号名称", "类型", "状态"],
        ["全站级", "3", "AGC运行状态", "单点遥信", "0：停运\n1：运行"],
        ["", "6", "AGC增闭锁状态", "单点遥信", "1：增闭锁状态"],
        ["", "7", "AGC增闭锁状态", "单点遥信", "1：减闭锁状态"],
        ["#1逆变器", "14", "#1逆变器开关机状态", "单点遥信", ""],
        ["", "15", "#1逆变器通讯状态", "单点遥信", ""],
        ["", "16", "#1逆变器故障状态", "单点遥信", ""],
        ["#2逆变器", "17", "#2逆变器开关机状态", "单点遥信", ""],
        ["", "18", "#2逆变器通讯状态", "单点遥信", ""],
        ["", "19", "#2逆变器故障状态", "单点遥信", ""],
    ]
    yt_rows = [
        ["", "遥调数据点表"],
        ["", "点号", "信号名称", "类型", "单位"],
        ["全站级", "0", "有功功率控制指令#PLC", "遥调", "MW"],
        ["", "2", "电压目标指令值", "遥调", "kV"],
    ]
    yk_rows = [
        ["", "遥控数据点表"],
        ["", "点号", "信号名称", "类型", "状态"],
        ["全站级", "0", "AGC投退", "遥控", "0：退出\n1：投入"],
        ["", "1", "AVC投退", "遥控", "0：退出\n1：投入"],
    ]
    return _make_xlsx(
        [
            ("说明", [["说明"], ["", ""], ["安全接入区按全量信息接入"]]),
            ("遥测数据点表", yc_rows),
            ("遥信数据点表", yx_rows),
            ("遥调数据点表", yt_rows),
            ("遥控数据点表", yk_rows),
        ]
    )


def _sample_oam_backup_tar(*, esn: str = "CLD2611E3R90142TF") -> bytes:
    """Create a realistic synthetic OAM backup .tar.gz with certs symlink and 4 base units."""
    buf = io.BytesIO()
    logger_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Device>\n"
        "    <!--created by version: 1.6.2_2611_r4-->\n"
        "    <LoggerInfo>\n"
        f"        <ESN>{esn}</ESN>\n"
        "        <ID>1</ID>\n"
        "        <BusiName>0142TF</BusiName>\n"
        "    </LoggerInfo>\n"
        "    <SouthInfo>\n"
        "        <Number>4</Number>\n"
        "        <TypeNumber>1</TypeNumber>\n"
        "        <YX>8</YX><YC>60</YC><YK>0</YK><SD>8</SD><DD>0</DD>\n"
        "    </SouthInfo>\n"
        "</Device>\n"
    ).encode()

    south_xml = (
        b'<?xml version="1.0" encoding="utf-8"?>\n'
        b"<Device>\n"
        b'    <Tag id="1"><ESN>NB01</ESN><BusiName>NB01</BusiName><Protocol>5</Protocol>'
        b"<Table>1</Table><Communication>1</Communication><ComPort>1</ComPort>"
        b"<Baudrate>9600</Baudrate><DataBits>8</DataBits><StopBits>1</StopBits>"
        b"<Parity>0</Parity><Endian>2</Endian><StartAddress>1</StartAddress>"
        b"<AlarmAddress>55001</AlarmAddress><PointNumber>20</PointNumber></Tag>\n"
        b"</Device>\n"
    )

    dev_list_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=dev_list_tar_buf, mode="w:gz") as inner:
        ti = tarfile.TarInfo(f"{esn}_device_list.xml")
        ti.mode = 0o777
        ti.size = len(south_xml)
        inner.addfile(ti, io.BytesIO(south_xml))

    xn_yaml = (
        b"Algorithm:\n"
        b"    AlgorithmType: '125'\n"
        b"    Version: V1\n"
        b"    AlgoSwitch: '1'\n"
        b"    AlgoStartupItem: '125'\n"
        b"    AlgoCtrlEnable: '0'\n"
        b"    AlgoCycle: '1'\n"
        b"    DeviceCycle: '10'\n"
        b"    Device:\n"
        b"    -   DeviceID: '4'\n"
        b"        Name: NB01\n"
        b"        ESN: NB01_4\n"
        b"        DeviceType: NB\n"
        b"        Parameter: {Capacity: '40', ApparentPower: '44', NameplatePowerFactor: '0.8'}\n"
        b"        DeviceRelation: {}\n"
    )

    algo_cfg_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=algo_cfg_tar_buf, mode="w:gz") as inner:
        ti = tarfile.TarInfo(f"{esn}_algo_config.yaml")
        ti.mode = 0o777
        ti.size = len(xn_yaml)
        inner.addfile(ti, io.BytesIO(xn_yaml))

    sgcc_yaml = (
        '"stations":\n'
        '-   "stationID": "1"\n'
        '    "loggerID": "1000000000167238"\n'
        '    "user": "pvcloud"\n'
        '    "password": "pvcloud"\n'
        '    "devices":\n'
        '    -   "deviceID": "255"\n'
        f'        "esn": "{esn}"\n'
        '        "tags":\n'
        '        -   "id": "1"\n'
        '            "addr": "64826"\n'
        '            "type": "1"\n'
        '            "offset": ""\n'
        '            "gain": "1"\n'
        '            "deadbandType": "0"\n'
        '            "deadbandValue": "0"\n'
        '        -   "id": "16391"\n'
        '            "addr": "64118"\n'
        '            "type": "1"\n'
        '            "offset": ""\n'
        '            "gain": "1"\n'
        '            "deadbandType": "0"\n'
        '            "deadbandValue": "0.00001"\n'
    ).encode()

    yc_syn = (
        "group_id,is_used,output_addr,output_type,expression,remark\r\n"
        "SYN_YC_03,1,64903,YC,( YC:9 ),全站有功功率\r\n"
        "SYN_YC_08,1,64908,YC,( YC:3 ) / 1000,A相电压\r\n"
    ).encode()
    yx_syn = (
        "group_id,is_used,output_addr,output_type,expression,remark\r\n"
        "SYN_YX_00,1,64800,YX,NOT YX:55001,#1逆变器通讯状态\r\n"
        "SYN_YX_26,1,64826,YX,0,终端（采集棒）告警\r\n"
    ).encode()

    sg_xlsx = _sungrow_model_xlsx()
    sg_xml = compile_south_model("SG100-150K系列_V1.1.29.xlsx", sg_xlsx).xml_bytes

    query_cfg = json.dumps(
        {
            "intervals": [{"id": 1, "interval_ms": 1000}],
            "devices": [{"esn": "NB01", "regList": []}],
        },
        ensure_ascii=False,
    ).encode()

    files: dict[str, bytes] = {
        "backup/device/logger_device.xml": logger_xml,
        "backup/device/south_device.xml": south_xml,
        f"backup/device/{esn}_device_list.xml": south_xml,
        f"backup/device/{esn}_device_list.tar.gz": dev_list_tar_buf.getvalue(),
        "backup/device/PointSelectionQueryConfig.json": query_cfg,
        "backup/point/1.xml": sg_xml,
        "backup/point_source/1#.xlsx": sg_xlsx,
        "backup/sgcc.yaml": sgcc_yaml,
        "backup/sgcc_trd.yaml": sgcc_yaml,
        "backup/agvc/YC_Synthetic.csv": yc_syn,
        "backup/agvc/YX_Synthetic.csv": yx_syn,
        "backup/algo_yaml/XN.yaml": xn_yaml,
        "backup/algo_yaml/XN-algo.yaml": (
            b"Algorithm:\n    AlgorithmType: '125'\n    Version: V1\n    Device: []\n"
        ),
        f"backup/algo_yaml/{esn}_algo_config.yaml": xn_yaml,
        f"backup/algo_yaml/{esn}_algo_config.tar.gz": algo_cfg_tar_buf.getvalue(),
        "backup/cert/sub/signkey.pem": b"FAKE-SM2-PRIVATE-KEY",
    }

    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for d in (
            "backup",
            "backup/device",
            "backup/point",
            "backup/point_source",
            "backup/agvc",
            "backup/algo_yaml",
            "backup/cert",
            "backup/cert/sub",
        ):
            di = tarfile.TarInfo(d)
            di.type = tarfile.DIRTYPE
            di.mode = 0o777
            tf.addfile(di)
        sym = tarfile.TarInfo("backup/cert/sub/cert_requests")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/oam/OAM/.pinnet_cert_requests/sub"
        sym.mode = 0o777
        tf.addfile(sym)
        for path, data in files.items():
            fi = tarfile.TarInfo(path)
            fi.mode = 0o777
            fi.size = len(data)
            tf.addfile(fi, io.BytesIO(data))
    return buf.getvalue()


def test_pure_python_south_model_compiler_huawei_and_modbus_telemetry_alarm():
    sg = compile_south_model("SG100-150K系列_V1.1.29.xlsx", _sungrow_model_xlsx())
    assert sg.protocol_code == "5"
    assert sg.telemetry_alarm is True
    sg_root = ET.fromstring(sg.xml_bytes)
    assert sg_root.findtext("Protocol") == "5"
    tags = sg_root.findall("Tag")
    # 18 info tags (15 YC + 3 YT) + 2 non-65534 alarm tags = 20
    assert len(tags) == 20
    # Virtual 65534 skipped, real 35044 fault alarm preserved as Type 13
    assert any(t.findtext("Addr") == "35044" and t.findtext("Type") == "13" for t in tags)
    assert sg.resolve_metric("ctrl_p").type_code == "7"
    assert sg.status_expressions(1, 55001)["开关机状态"].startswith("YC:")

    hw = compile_south_model("SUN2000_5.0.xlsx", _huawei_model_xlsx())
    assert hw.protocol_code == "1"
    assert hw.is_huawei is True
    hw_root = ET.fromstring(hw.xml_bytes)
    hw_tags = hw_root.findall("Tag")
    # 16 info tags + 1 bit alarm (32008 bit 0x00; 32000 bit=N/A skipped; 65534 skipped)
    assert len(hw_tags) == 17
    assert any(t.findtext("Addr") == "32008" and t.findtext("Type") == "9" for t in hw_tags)


async def test_chat_input_updates_oam_pack_multi_vendor_15_devices_and_algo(client):
    backup_bytes = _sample_oam_backup_tar()
    sg_model_bytes = _sungrow_model_xlsx()
    res = await client.post(
        "/input",
        data={
            "message": (
                "把这个包修改成这个15个设备的，南北向都改一下设备数量，"
                "南向点表都用这个，北向只改逆变器数量："
                "SG20RT 1台，SG40CX 1台，SG50CX 1台，SG100CX 6台，SG110CX 6台。"
                "算法的参数配置只写逆变器容量 视在功率 铭牌功率因数 "
                "视在功率是逆变器容量的1.1倍 铭牌功率因数固定0.8"
            )
        },
        files=[
            ("files", ("OAM_backup_20261208_144440.tar.gz", backup_bytes, "application/gzip")),
            (
                "files",
                (
                    "SG100-150K系列_V1.1.29.xlsx",
                    sg_model_bytes,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
            ),
        ],
    )
    assert res.status_code == 200
    body = res.json()
    assert body["kind"] == "chat"
    pkg = body["chat"]["package"]
    assert pkg is not None
    assert pkg["filename"].endswith(".tar.gz")

    dl = await client.get(pkg["download_url"])
    assert dl.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(dl.content), mode="r:gz") as out_tar:
        names = {m.name for m in out_tar.getmembers()}
        assert "backup/cert/sub/cert_requests" in names
        assert out_tar.getmember("backup/cert/sub/cert_requests").issym()
        assert out_tar.extractfile("backup/cert/sub/signkey.pem").read() == b"FAKE-SM2-PRIVATE-KEY"

        south_root = ET.fromstring(out_tar.extractfile("backup/device/south_device.xml").read())
        tags = south_root.findall("Tag")
        assert len(tags) == 15
        assert [t.findtext("AlarmAddress") for t in tags] == [str(55001 + i) for i in range(15)]
        starts = [int(t.findtext("StartAddress")) for t in tags]
        assert starts == [1 + i * 20 for i in range(15)]

        # Nested device list tarball is also updated
        inner_raw = out_tar.extractfile("backup/device/CLD2611E3R90142TF_device_list.tar.gz").read()
        with tarfile.open(fileobj=io.BytesIO(inner_raw), mode="r:gz") as inner_tar:
            inner_xml = inner_tar.extractfile("CLD2611E3R90142TF_device_list.xml").read()
            assert len(ET.fromstring(inner_xml).findall("Tag")) == 15

        # Synthetic formulas updated to 15 devices (/ 15000 for kV average)
        yc_csv = out_tar.extractfile("backup/agvc/YC_Synthetic.csv").read().decode("utf-8")
        assert "/ 15000,A相电压" in yc_csv
        assert "YC:289" in yc_csv  # NB15 P address (14*20 + 9 = 289)

        # North channel updated with 15 units
        sgcc_txt = out_tar.extractfile("backup/sgcc.yaml").read().decode("utf-8")
        assert '"deviceID": "15"' in sgcc_txt
        assert '"id": "16554"' in sgcc_txt

        # Algorithm YAML parameters & writable Type=7 control points
        xn_txt = out_tar.extractfile("backup/algo_yaml/XN.yaml").read().decode("utf-8")
        assert "{Capacity: '20', ApparentPower: '22', NameplatePowerFactor: '0.8'}" in xn_txt
        assert "{Capacity: '110', ApparentPower: '121', NameplatePowerFactor: '0.8'}" in xn_txt
        algo_txt = out_tar.extractfile("backup/algo_yaml/XN-algo.yaml").read().decode("utf-8")
        # Sungrow ctrl_p tag is id=17 -> addr=17, type='7'
        assert "PCtrl: ['17', '10.0', '7', '0.0', '0']" in algo_txt


async def test_chat_input_with_chuzhou_north_excel_and_followup_edit(client):
    backup_bytes = _sample_oam_backup_tar()
    hw_bytes = _huawei_model_xlsx()
    north_bytes = _chuzhou_north_2dev_xlsx()
    dev_table = _make_xlsx(
        [
            (
                "南向设备",
                [
                    ["设备清单"],
                    ["主站序号", "设备名称", "通讯地址", "额定功率(kW)", "设备型号"],
                    ["1", "NB01", "7", "100", "SUN2000_5.0"],
                    ["2", "NB02", "8", "100", "SUN2000_5.0"],
                ],
            )
        ]
    )

    res1 = await client.post(
        "/input",
        data={"message": "按附带北向主站点表和设备清单出包"},
        files=[
            ("files", ("OAM_backup_test.tar.gz", backup_bytes, "application/gzip")),
            ("files", ("SUN2000_5.0.xlsx", hw_bytes, "application/octet-stream")),
            ("files", ("north_chuzhou.xlsx", north_bytes, "application/octet-stream")),
            ("files", ("devices.xlsx", dev_table, "application/octet-stream")),
        ],
    )
    assert res1.status_code == 200
    chat1 = res1.json()["chat"]
    session_id = chat1["session_id"]
    dl1 = await client.get(chat1["package"]["download_url"])
    with tarfile.open(fileobj=io.BytesIO(dl1.content), mode="r:gz") as tf1:
        sgcc1 = tf1.extractfile("backup/sgcc.yaml").read().decode("utf-8")
        assert '"id": "16391"' in sgcc1
        assert '"id": "25089"' in sgcc1
        assert '"id": "24577"' in sgcc1
        # AGC增闭锁 vs 减闭锁 from status text mapped cleanly
        assert '"addr": "64003"' in sgcc1
        assert '"addr": "64004"' in sgcc1

    # Turn 2: multi-turn follow-up edit without re-uploading files
    res2 = await client.post(
        "/input",
        data={
            "session_id": session_id,
            "message": "把NB02的通讯地址改成12，容量改成110kW",
        },
    )
    assert res2.status_code == 200
    chat2 = res2.json()["chat"]
    assert chat2["package"] is not None
    dl2 = await client.get(chat2["package"]["download_url"])
    with tarfile.open(fileobj=io.BytesIO(dl2.content), mode="r:gz") as tf2:
        south2 = ET.fromstring(tf2.extractfile("backup/device/south_device.xml").read())
        assert [t.attrib["id"] for t in south2.findall("Tag")] == ["7", "12"]
        xn2 = tf2.extractfile("backup/algo_yaml/XN.yaml").read().decode("utf-8")
        assert "Name: NB02" in xn2
        assert "{Capacity: '110', ApparentPower: '121', NameplatePowerFactor: '0.8'}" in xn2

    hist = await client.get(f"/sessions/{session_id}")
    assert hist.status_code == 200
    bot_msgs = [m for m in hist.json()["messages"] if m["role"] == "assistant"]
    assert len(bot_msgs) == 2
    assert len(bot_msgs[0]["packages"]) == 1
    assert len(bot_msgs[1]["packages"]) == 1


async def test_oam_package_download_isolation_and_tar_safety(client):
    backup_bytes = _sample_oam_backup_tar()
    res = await client.post(
        "/input",
        data={"message": "改成1台设备 NB01"},
        files=[("files", ("base.tar.gz", backup_bytes, "application/gzip"))],
    )
    assert res.status_code == 200
    pkg_url = res.json()["chat"]["package"]["download_url"]

    # Another user cannot download this session's package
    forbidden = await client.get(pkg_url, headers={"x-user-id": "other-user"})
    assert forbidden.status_code == 404

    # Unsafe tar archive containing .. path traversal is rejected with 400
    bad_buf = io.BytesIO()
    with tarfile.open(fileobj=bad_buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo("backup/../../evil.txt")
        ti.size = 4
        tf.addfile(ti, io.BytesIO(b"evil"))
    bad_res = await client.post(
        "/input",
        data={"message": "改包"},
        files=[("files", ("bad.tar.gz", bad_buf.getvalue(), "application/gzip"))],
    )
    assert bad_res.status_code == 400


async def test_multiline_ocr_device_screenshot_builds_exact_11_devices(client, monkeypatch):
    import importlib

    main = importlib.import_module("support_agent.main")
    ocr_text = "\n".join(
        [
            "数采E 设备清单",
            "(现场截图样例)",
            "序号",
            "设备名称",
            "通讯地址",
            "额定功率(kW)",
            "ESN",
            "1", "1NB01", "7", "150", "SUN2000-3.0 11",
            "2", "1NB02", "6", "150", "SUN2000-3.0 12",
            "3", "1NB03", "4", "100", "SUN2000-5.0 13",
            "4", "2NB01", "5", "150", "SUN2000-3.0 21",
            "5", "2NB02", "3", "150", "SUN2000-3.0 22",
            "6", "2NB03", "2", "100", "SUN2000-5.0 23",
            "7", "4NB01", "1", "150", "SUN2000-3.0 41",
            "8", "3NB01", "8", "150", "SUN2000-3.0 31",
            "9", "3NB02", "9", "150", "SUN2000-3.0 32",
            "10", "5NB01", "10", "150", "SUN2000-3.0 51",
            "11", "5NB02", "11", "100", "SUN2000-5.0 52",
        ]
    )
    monkeypatch.setattr(main, "recognize_image", lambda _data: ocr_text)

    res = await client.post(
        "/input",
        data={"message": "按截图的11台设备修改数采E备份包"},
        files=[
            ("files", ("base.tar.gz", _sample_oam_backup_tar(), "application/gzip")),
            ("files", ("SUN2000_3.0.xlsx", _huawei_model_xlsx("3.0"), "application/octet-stream")),
            ("files", ("SUN2000_5.0.xlsx", _huawei_model_xlsx("5.0"), "application/octet-stream")),
            ("files", ("devices.png", b"fake-png", "image/png")),
        ],
    )
    assert res.status_code == 200
    pkg = res.json()["chat"]["package"]
    assert pkg is not None
    dl = await client.get(pkg["download_url"])
    with tarfile.open(fileobj=io.BytesIO(dl.content), mode="r:gz") as tf:
        tags = ET.fromstring(tf.extractfile("backup/device/south_device.xml").read()).findall("Tag")
        assert len(tags) == 11
        assert [t.findtext("BusiName") for t in tags] == [
            "1NB01", "1NB02", "1NB03", "2NB01", "2NB02", "2NB03",
            "4NB01", "3NB01", "3NB02", "5NB01", "5NB02",
        ]
        assert [int(t.attrib["id"]) for t in tags] == [7, 6, 4, 5, 3, 2, 1, 8, 9, 10, 11]
        assert [t.findtext("ESN") for t in tags] == [
            "11", "12", "13", "21", "22", "23", "41", "31", "32", "51", "52"
        ]


async def test_oam_privacy_routing_never_calls_remote_across_qwen_states(
    client, db_session, monkeypatch, caplog
):
    main = __import__("support_agent.main", fromlist=["*"])
    caplog.set_level(logging.INFO)
    marker = "SYNTHETIC_PRIVATE_SITE_99"
    monkeypatch.setattr(
        main,
        "recognize_image",
        lambda _data: f"站点名称:{marker}\n未知设备表格式\n备注:待人工确认",
    )

    remote_calls = 0

    async def fake_extract_oam(self, system_prompt: str, user_text: str):
        if not self.local:
            nonlocal remote_calls
            remote_calls += 1
            raise AssertionError("数采E路径严禁调用 DeepSeek 远程模型")
        mode = fake_extract_oam.mode
        if mode == "timeout":
            raise TimeoutError("local qwen timeout")
        if mode == "ok":
            return {
                "devices": [
                    {"order": 1, "name": "NB01", "address": 1, "power_kw": 100, "model": "5.0"}
                ],
                "target_count": 1,
            }
        return None

    fake_extract_oam.mode = "ok"
    monkeypatch.setattr(OpenAICompatibleClient, "extract_oam_json", fake_extract_oam)

    # Case 1 & 3: remote enabled + local Qwen healthy / timeout
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None,
        auth_enabled=False,
        privacy_routing_enabled=True,
        approved_remote_payloads=(),
        auto_public_chat=True,
        llm_base_url="https://api.deepseek.com",
        llm_api_key="fake-ds",
        llm_model="deepseek-chat",
        local_llm_base_url="http://127.0.0.1:8001/v1",
        local_llm_model="qwen3-8b",
    )

    r_ok = await client.post(
        "/input",
        data={"message": "按这张数采E现场截图先提取资料"},
        files=[("files", ("site_cap.png", b"png", "image/png"))],
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["chat"]["status"] == "needs_clarification"
    assert r_ok.json()["chat"]["privacy_scope"] == "private"
    assert r_ok.json()["chat"]["skill_id"] == "oam_pack"

    fake_extract_oam.mode = "timeout"
    r_timeout = await client.post(
        "/input",
        data={"message": "按这张数采E现场截图继续提取"},
        files=[("files", ("site_cap.png", b"png", "image/png"))],
    )
    assert r_timeout.status_code == 200
    assert r_timeout.json()["chat"]["status"] == "needs_clarification"
    assert r_timeout.json()["chat"]["privacy_scope"] == "private"

    # Case 2: local Qwen missing/unavailable while remote DeepSeek configured
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None,
        auth_enabled=False,
        privacy_routing_enabled=True,
        allow_remote_llm=True,
        approved_remote_payloads=("a" * 64,),
        llm_base_url="https://api.deepseek.com",
        llm_api_key="fake-ds",
        llm_model="deepseek-chat",
        local_llm_base_url=None,
        local_llm_model=None,
    )
    r_nolocal = await client.post(
        "/input",
        data={"message": "按这张数采E现场截图继续补充"},
        files=[("files", ("site_cap.png", b"png", "image/png"))],
    )
    assert r_nolocal.status_code == 200
    assert r_nolocal.json()["chat"]["status"] == "needs_clarification"
    assert remote_calls == 0
    assert marker not in caplog.text

    # Standalone public question still routes to DeepSeek normally when auth + public_chat enabled
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None,
        auth_enabled=True,
        confirmation_secret="test-secret-pub-0123456789",
        privacy_routing_enabled=True,
        approved_remote_payloads=(),
        auto_public_chat=True,
        llm_base_url="https://api.deepseek.com",
        llm_api_key="fake-ds",
        llm_model="deepseek-chat",
        local_llm_base_url="http://127.0.0.1:8001/v1",
        local_llm_model="qwen3-8b",
    )
    db_session.add(
        UserAccount(username="pubuser", password_hash=hash_password("pass-pub-123"), role="user")
    )
    await db_session.commit()
    pub_login = await client.post(
        "/auth/login", json={"username": "pubuser", "password": "pass-pub-123"}
    )
    pub_headers = {"X-CSRF-Token": pub_login.json()["csrf_token"]}
    monkeypatch.setattr(OpenAICompatibleClient, "classify_public", AsyncMock(return_value=True))

    async def fake_answer_general(self, question: str, history=None, *, routed_public=False):
        assert routed_public and not self.local
        return "巴黎"

    monkeypatch.setattr(OpenAICompatibleClient, "answer_general", fake_answer_general)
    pub = await client.post("/input", data={"message": "法国首都是哪里？"}, headers=pub_headers)
    assert pub.status_code == 200
    assert pub.json()["chat"]["answer_source"] == "general_remote"


@pytest.mark.parametrize("stream", [False, True])
async def test_oam_skill_consultation_point_zip_and_false_trigger_guard(client, db_session, stream):
    assert "四种交付模式" in instructions("oam_pack")
    assert select_skill("帮我制作北向点表").identifier == "point_table"
    assert select_skill("数采E告警通信中断怎么排查").identifier == "site_troubleshooting"
    assert (
        select_skill("怎么测试数采E北向通道通没通？在ssh连接里面怎么发报文？").identifier
        == "site_troubleshooting"
    )
    assert select_skill("数采E怎么接入？").identifier == "oam_pack"

    # 1. Pure text consultation
    consult = await client.post("/input", data={"message": "数采E怎么接入？需要什么资料？"})
    assert consult.status_code == 200
    c_body = consult.json()["chat"]
    assert c_body["skill_id"] == "oam_pack"
    assert c_body["privacy_scope"] == "private"
    assert c_body["package"] is None
    assert "点表 ZIP" in c_body["answer"]
    audits = (
        await db_session.scalars(
            select(AuditLog).where(
                AuditLog.resource == c_body["session_id"],
                AuditLog.action == "business_skill_activated",
            )
        )
    ).all()
    assert audits and audits[0].detail["skill"] == "oam_pack"

    # 2. Generic .xlsx upload must NOT accidentally trigger OAM
    generic_xlsx = _make_xlsx([("月报", [["日期", "电量"], ["2026-12-01", "100"]])])
    bad_generic = await client.post(
        "/input",
        data={"message": "帮我看看这个表格"},
        files=[("files", ("monthly.xlsx", generic_xlsx, "application/octet-stream"))],
    )
    assert bad_generic.status_code == 400
    assert (await db_session.scalar(select(func.count()).select_from(OamSessionContext))) == 0

    # 3. Point Pack ZIP without base .tar.gz backup
    dev_table = _make_xlsx(
        [
            (
                "南向设备",
                [
                    ["序号", "设备名称", "通讯地址", "额定功率", "设备型号"],
                    ["1", "NB01", "7", "100", "SUN2000_5.0"],
                    ["2", "NB02", "8", "100", "SUN2000_5.0"],
                ],
            )
        ]
    )
    zip_res = await client.post(
        "/input/stream" if stream else "/input",
        data={"message": "无底包，请按附件导出数采E点表 ZIP"},
        files=[
            ("files", ("SUN2000_5.0.xlsx", _huawei_model_xlsx(), "application/octet-stream")),
            (
                "files",
                ("north_chuzhou.xlsx", _chuzhou_north_2dev_xlsx(), "application/octet-stream"),
            ),
            ("files", ("devices.xlsx", dev_table, "application/octet-stream")),
        ],
    )
    assert zip_res.status_code == 200
    if stream:
        assert 'event: stage\ndata: {"stage": "skill", "name": "oam_pack"}' in zip_res.text
        terminal = zip_res.text.strip().split("\n\n")[-1]
        assert terminal.startswith("event: done\ndata: ")
        z_chat = json.loads(terminal.split("\ndata: ", 1)[1])["chat"]
    else:
        z_chat = zip_res.json()["chat"]
    assert z_chat["skill_id"] == "oam_pack"
    assert z_chat["status"] == "completed"
    assert z_chat["user_message_id"] and z_chat["message_id"]
    pkg = z_chat["package"]
    assert pkg is not None
    assert pkg["package_type"] == "point_pack_zip"
    assert pkg["filename"].endswith(".zip")

    z_msgs = (
        await db_session.scalars(select(Message).where(Message.session_id == z_chat["session_id"]))
    ).all()
    assert len(z_msgs) == 2
    assert {m.role for m in z_msgs} == {"user", "assistant"}
    z_artifacts = (
        await db_session.scalars(
            select(OamPackageArtifact).where(OamPackageArtifact.session_id == z_chat["session_id"])
        )
    ).all()
    assert len(z_artifacts) == 1
    assert z_artifacts[0].message_id == z_chat["message_id"]
    z_audits = (
        await db_session.scalars(
            select(AuditLog).where(
                AuditLog.resource == z_chat["session_id"],
                AuditLog.action == "business_skill_activated",
            )
        )
    ).all()
    assert len(z_audits) == 1
    assert z_audits[0].detail["mode"] == "point_pack_zip"

    dl = await client.get(pkg["download_url"])
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
        assert "south/south_device.xml" in zf.namelist()
        assert "north/sgcc.yaml" in zf.namelist()
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["delivery_type"] == "point_pack_zip"
        assert manifest["south_devices"] == 2
        assert "verification_report.md" in zf.namelist()

    # 4. Original point_table & site_troubleshooting routes preserved
    pt = await client.post("/chat", json={"message": "请制作南向点表"})
    assert pt.json()["next_action"] == "point_table"


async def test_formal_pack_gates_debug_pack_and_invalidation(client, db_session):
    backup_1 = _sample_oam_backup_tar(esn="CLD2611E3R90142TF")
    backup_2 = _sample_oam_backup_tar(esn="CLD2611E3R99999XX")
    hw_bytes = _huawei_model_xlsx()

    # (a) Candidate backup without confirm -> blocked
    cand = await client.post(
        "/input",
        data={"message": "先检查一下这个候选底包"},
        files=[("files", ("cand.tar.gz", backup_1, "application/gzip"))],
    )
    assert cand.status_code == 200
    cand_chat = cand.json()["chat"]
    assert cand_chat["status"] == "needs_clarification"
    assert cand_chat["package"] is None
    cand_msgs = (
        await db_session.scalars(
            select(Message).where(Message.session_id == cand_chat["session_id"])
        )
    ).all()
    assert len(cand_msgs) == 2
    cand_audits = (
        await db_session.scalars(
            select(AuditLog).where(
                AuditLog.resource == cand_chat["session_id"],
                AuditLog.action == "business_skill_activated",
            )
        )
    ).all()
    assert len(cand_audits) == 1
    cand_artifacts = (
        await db_session.scalars(
            select(OamPackageArtifact).where(
                OamPackageArtifact.session_id == cand_chat["session_id"]
            )
        )
    ).all()
    assert len(cand_artifacts) == 0

    # (b) Mismatched target ESN -> blocked
    mismatch = await client.post(
        "/input",
        data={"message": "把目标ESN CLD999999999 的包改成1台设备 NB01"},
        files=[("files", ("base.tar.gz", backup_1, "application/gzip"))],
    )
    assert mismatch.status_code == 200
    assert mismatch.json()["chat"]["status"] == "needs_clarification"
    assert mismatch.json()["chat"]["package"] is None

    # (c) Unmatched non-control North point -> formal pack blocked, 0 artifacts stored
    north_unmatched = _make_xlsx(
        [
            (
                "遥测数据点表",
                [["", "点号", "信号名称", "单位"], ["全站", "0", "神秘未定义遥测点", "kW"]],
            ),
            ("遥信数据点表", [["", "点号", "信号名称"], ["全站", "3", "AGC运行状态"]]),
        ]
    )
    dev_table = _make_xlsx(
        [
            (
                "南向设备",
                [
                    ["序号", "设备名称", "通讯地址", "额定功率", "型号"],
                    ["1", "NB01", "7", "100", "5.0"],
                ],
            )
        ]
    )
    # (c) Unmatched non-control point -> one-step pending-fill debug pack with full unmatched list
    blocked = await client.post(
        "/input",
        data={"message": "按附带北向主站点表出包"},
        files=[
            ("files", ("base.tar.gz", backup_1, "application/gzip")),
            ("files", ("SUN2000_5.0.xlsx", hw_bytes, "application/octet-stream")),
            ("files", ("north_bad.xlsx", north_unmatched, "application/octet-stream")),
            ("files", ("devices.xlsx", dev_table, "application/octet-stream")),
        ],
    )
    assert blocked.status_code == 200
    b_chat = blocked.json()["chat"]
    assert b_chat["status"] == "completed"
    assert b_chat["package"] is not None
    assert b_chat["package"]["package_type"] == "oam_debug"
    assert "_联调_待补点_" in b_chat["package"]["filename"]
    assert "神秘未定义遥测点" in b_chat["answer"]
    assert "待手动补齐未匹配点位" in b_chat["answer"]
    assert (await db_session.scalar(select(func.count()).select_from(OamPackageArtifact))) == 1

    # (e) Replacing with an unconfirmed candidate backup still enforces target confirmation
    reupload = await client.post(
        "/input",
        data={"session_id": b_chat["session_id"], "message": "先检查一下这个候选新底包是不是目标设备"},
        files=[("files", ("new_base.tar.gz", backup_2, "application/gzip"))],
    )
    assert reupload.status_code == 200
    assert reupload.json()["chat"]["status"] == "needs_clarification"
    assert reupload.json()["chat"]["package"] is None
    reup_ctx = await db_session.get(OamSessionContext, b_chat["session_id"])
    assert reup_ctx is not None
    assert reup_ctx.last_plan["_meta"]["target_confirmed"] is False
    assert reup_ctx.last_plan["_meta"]["logger_esn"] == "CLD2611E3R99999XX"
    assert reup_ctx.last_plan.get("devices")
    assert (await db_session.scalar(select(func.count()).select_from(OamPackageArtifact))) == 1

    # (f1) Unmatched control point (遥控/遥调) -> one-step pending-fill debug pack listing control items
    north_bad_ctrl = _make_xlsx(
        [
            ("遥测数据点表", [["", "点号", "信号名称"], ["全站", "0", "A相电压"]]),
            ("遥调数据点表", [["", "点号", "信号名称"], ["全站", "0", "不存在的控制遥调点"]]),
        ]
    )
    ctrl_pack = await client.post(
        "/input",
        data={"message": "按附带表出包"},
        files=[
            ("files", ("base.tar.gz", backup_1, "application/gzip")),
            ("files", ("SUN2000_5.0.xlsx", hw_bytes, "application/octet-stream")),
            ("files", ("north_ctrl_bad.xlsx", north_bad_ctrl, "application/octet-stream")),
            ("files", ("devices.xlsx", dev_table, "application/octet-stream")),
        ],
    )
    assert ctrl_pack.status_code == 200
    ctrl_chat = ctrl_pack.json()["chat"]
    assert ctrl_chat["status"] == "completed"
    assert ctrl_chat["package"] is not None
    assert ctrl_chat["package"]["package_type"] == "oam_debug"
    assert "_联调_待补点_" in ctrl_chat["package"]["filename"]
    assert "不存在的控制遥调点" in ctrl_chat["answer"]
    assert "控制类未匹配点" in ctrl_chat["answer"]

    # (f2) Duplicate IOA in same channel -> hard-blocked
    north_dup_ioa = _make_xlsx(
        [
            (
                "遥测数据点表",
                [
                    ["", "点号", "信号名称", "单位"],
                    ["#1逆变器", "20", "#1逆变器A相电压", "kV"],
                    ["#1逆变器", "20", "#1逆变器B相电压", "kV"],
                ],
            )
        ]
    )
    dup_block = await client.post(
        "/input",
        data={"message": "按附带北向出包"},
        files=[
            ("files", ("base.tar.gz", backup_1, "application/gzip")),
            ("files", ("SUN2000_5.0.xlsx", hw_bytes, "application/octet-stream")),
            ("files", ("north_dup.xlsx", north_dup_ioa, "application/octet-stream")),
            ("files", ("devices.xlsx", dev_table, "application/octet-stream")),
        ],
    )
    assert dup_block.status_code == 200
    assert dup_block.json()["chat"]["status"] == "needs_clarification"
    assert dup_block.json()["chat"]["package"] is None
    assert "重复 104 地址" in dup_block.json()["chat"]["answer"]

    # (f3) Read-only telemetry point misconfigured as PCtrl without writable Type=7 -> blocked
    broken_ctrl_xlsx = _make_xlsx(
        [
            (
                "SG_BROKEN版本",
                [
                    [
                        "设备类型", "设备型号", "协议类型", "接口协议版本",
                        "协议版本号", "厂商名称", "是否为遥测告警",
                    ],
                    ["组串式逆变器", "SG_BROKEN", "MODBUS", "1.0", "V1.0", "阳光电源", "1"],
                ],
            ),
            (
                "SG_BROKEN信息点表",
                [
                    [
                        "信号名称", "功能类型", "数据类型", "单位", "增益", "地址",
                        "寄存器个数", "是否持久化", "备注信息", "偏移量",
                        "是否有别名", "别名", "BIT",
                    ],
                    _pt("A相电压", "遥测", "UINT16", "V", "10.0", "35015", "1", "1"),
                    _pt("有功功率", "遥测", "INT32", "kW", "1000.0", "35021", "2", "1"),
                    _pt("限功率实际值", "遥测", "UINT32", "kW", "10.0", "45038", "2", "0"),
                ],
            ),
            (
                "SG_BROKEN告警点表",
                [
                    [
                        "父告警名称", "子告警名称", "告警ID", "原因ID",
                        "告警级别", "告警类型", "寄存器地址", "bit位",
                    ],
                    ["设备通信中断", "设备通信中断", "65534", "1", "重要", "自检", "65534", "N/A"],
                ],
            ),
        ]
    )
    ro_ctrl = await client.post(
        "/input",
        data={"message": "把这个包修改成1台设备 NB01"},
        files=[
            ("files", ("base.tar.gz", backup_1, "application/gzip")),
            ("files", ("SG_BROKEN.xlsx", broken_ctrl_xlsx, "application/octet-stream")),
        ],
    )
    assert ro_ctrl.status_code == 200
    assert ro_ctrl.json()["chat"]["status"] == "needs_clarification"
    assert ro_ctrl.json()["chat"]["package"] is None
    assert "只读遥测" in ro_ctrl.json()["chat"]["answer"]

    # (g) Overlapping internal StartAddress intervals rejected by validate_south_intervals
    bad_south = ET.fromstring(
        "<Device>"
        '<Tag id="1"><ComPort>1</ComPort><BusiName>NB01</BusiName>'
        "<StartAddress>1</StartAddress><PointNumber>20</PointNumber><AlarmAddress>55001</AlarmAddress></Tag>"
        '<Tag id="2"><ComPort>1</ComPort><BusiName>NB02</BusiName>'
        "<StartAddress>10</StartAddress><PointNumber>20</PointNumber><AlarmAddress>55002</AlarmAddress></Tag>"
        "</Device>"
    )
    with pytest.raises(ValueError, match="区间重叠"):
        validate_south_intervals(bad_south)


async def test_oam_kb_model_access_control_respects_acl_and_admin_policy(
    client, db_session, tmp_path
):
    kb_dir = tmp_path / "acl_kb"
    model_dir = kb_dir / "数采E" / "南向型号点表"
    model_dir.mkdir(parents=True)
    (model_dir / "SUN2000_5.0_PRIVATE.xlsx").write_bytes(_huawei_model_xlsx("5.0"))

    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None,
        auth_enabled=True,
        knowledge_access_enabled=True,
        confirmation_secret="test-secret-acl-1234567890",
        knowledge_base_dir=str(kb_dir),
        backup_dir=str(tmp_path / "backups"),
        log_dir=str(tmp_path / "logs"),
    )
    db_session.add(
        UserAccount(username="alice", password_hash=hash_password("pass-alice"), role="user")
    )
    db_session.add(
        UserAccount(username="admin", password_hash=hash_password("pass-admin"), role="admin")
    )
    await db_session.commit()

    alice_login = await client.post(
        "/auth/login", json={"username": "alice", "password": "pass-alice"}
    )
    alice_headers = {"X-CSRF-Token": alice_login.json()["csrf_token"]}
    alice_res = await client.post(
        "/input",
        headers=alice_headers,
        data={"message": "把这个包修改成1台设备 SUN2000-5.0"},
        files=[("files", ("base.tar.gz", _sample_oam_backup_tar(), "application/gzip"))],
    )
    assert alice_res.status_code == 200
    assert alice_res.json()["chat"]["status"] == "needs_clarification"
    assert alice_res.json()["chat"]["package"] is None

    # Switch to admin session (clean cookies) -> admin retains KB model access per policy
    client.cookies.clear()
    admin_login = await client.post(
        "/auth/login", json={"username": "admin", "password": "pass-admin"}
    )
    admin_headers = {"X-CSRF-Token": admin_login.json()["csrf_token"]}
    admin_res = await client.post(
        "/input",
        headers=admin_headers,
        data={"message": "把这个包修改成1台设备 SUN2000-5.0"},
        files=[("files", ("base.tar.gz", _sample_oam_backup_tar(), "application/gzip"))],
    )
    assert admin_res.status_code == 200
    assert admin_res.json()["chat"]["status"] == "completed"
    assert admin_res.json()["chat"]["package"] is not None
    assert "SUN2000_5.0_PRIVATE.xlsx" in admin_res.json()["chat"]["answer"]


async def test_low_evidence_fallback_warns_uncertainty_and_keeps_troubleshooting_unblocked(
    client, db_session
):
    # Empty KB PV query: status=failed + explicit uncertainty disclaimer + hints
    low = await client.post(
        "/input",
        data={
            "message": (
                "怎么测试数采E北向通道通没通？"
                "ChannelServer TLS handshake failed unexpected eof 怎么排查？"
            )
        },
    )
    assert low.status_code == 200
    chat = low.json()["chat"]
    assert chat["skill_id"] == "site_troubleshooting"
    assert chat["status"] == "failed"
    assert "未命中完整确切的专项答案" in chat["answer"]
    assert "不一定完全适用" in chat["answer"]
    assert "宽泛核查方向" in chat["answer"]

    # Non-PV internal query keeps standard refusal without fabricated technical hints
    non_pv = await client.post("/input", data={"message": "我司内部食堂报销流程是什么？"})
    assert non_pv.status_code == 200
    assert non_pv.json()["chat"]["status"] == "failed"
    non_pv_ans = non_pv.json()["chat"]["answer"]
    assert (
        "资料不足以确定答案" in non_pv_ans
        or "当前知识库没有找到足够可靠的依据" in non_pv_ans
    )


def test_oam_pack_does_not_hijack_conceptual_or_tool_questions():
    from support_agent.services.business_skills import select_skill

    for q in (
        "把全站无功那个合成点去掉之后会对北向和群调群控有什么影响？",
        "数采E本地有没有生成YAML和点表的工具软件，南向和北向分别用什么文件？",
        "群调群控 algo-master 代码里共享内存（shmget）锁步协议怎么和 OAM 配合？",
    ):
        skill = select_skill(q)
        assert skill is None or skill.identifier != "oam_pack"

    q_tool = "数采E本地有没有生成YAML和点表的工具软件，南向和北向分别用什么文件？"
    assert select_skill(q_tool) is None
    assert select_skill("怎么做一套南向点表？").identifier == "point_table"


async def test_oam_followup_without_action_verb_routes_and_flags_count_mismatch(
    client, db_session, monkeypatch
):
    main = __import__("support_agent.main", fromlist=["*"])
    monkeypatch.setattr(main, "recognize_image", lambda _data: "现场设备照片\n待确认")
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None,
        auth_enabled=False,
        privacy_routing_enabled=True,
        allow_remote_llm=False,
    )
    try:
        r1 = await client.post(
            "/input",
            data={"message": "按安徽点表帮我做一下数采E tar.gz 包"},
            files=[("files", ("site.png", b"png", "image/png"))],
        )
        assert r1.status_code == 200
        sid = r1.json()["chat"]["session_id"]
        assert r1.json()["chat"]["skill_id"] == "oam_pack"

        r2 = await client.post(
            "/input",
            data={
                "session_id": sid,
                "message": "型号阳光 容量1台20 1台400 1台50 6台1000 6台1100 通信地址1-12",
            },
        )
        assert r2.status_code == 200
        chat2 = r2.json()["chat"]
        assert chat2["skill_id"] == "oam_pack"
        assert "15 台" in chat2["answer"]
        assert "12 个地址" in chat2["answer"]

        r3 = await client.post(
            "/input",
            data={
                "session_id": sid,
                "message": "型号阳光 容量1台20 1台400 1台50 3台1000 6台1100 通信地址1-12",
            },
        )
        assert r3.status_code == 200
        chat3 = r3.json()["chat"]
        assert chat3["skill_id"] == "oam_pack"
        assert "已识别南向设备 12 台" in chat3["answer"]
    finally:
        app.dependency_overrides.clear()


async def test_oam_grouped_device_spec_validates_and_expands():
    from support_agent.services.oam_pack import extract_device_plan

    plan = await extract_device_plan(
        prompt="型号阳光 容量1台20 1台400 1台50 3台1000 6台1100 通信地址1-12",
        image_texts=[],
        device_table_files=[],
        base_devices=[],
        base_algo_exists=False,
    )
    assert len(plan.devices) == 12
    assert [d.address for d in plan.devices] == list(range(1, 13))
    assert [d.power_kw for d in plan.devices] == [20.0, 400.0, 50.0] + [1000.0] * 3 + [1100.0] * 6
    assert all(d.model_hint == "阳光" for d in plan.devices)

    with pytest.raises(ValueError, match="总台数与容量分组明细不一致"):
        await extract_device_plan(
            prompt="共12台 型号阳光 容量1台20 1台400 1台50 6台1000 6台1100",
            image_texts=[],
            device_table_files=[],
            base_devices=[],
            base_algo_exists=False,
        )


async def test_oam_falls_back_to_remote_deepseek_when_local_missing_and_unrestricted(
    client, db_session, monkeypatch
):
    main = __import__("support_agent.main", fromlist=["*"])
    monkeypatch.setattr(main, "recognize_image", lambda _data: "未知格式截图\n设备清单待解析")
    called_with_local: list[bool] = []

    async def fake_extract_oam(self, system_prompt: str, user_text: str):
        called_with_local.append(self.local)
        return {
            "devices": [
                {"order": 1, "name": "NB01", "address": 1, "power_kw": 100, "model": "SG100CX"}
            ],
            "target_count": 1,
        }

    monkeypatch.setattr(OpenAICompatibleClient, "extract_oam_json", fake_extract_oam)
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None,
        auth_enabled=False,
        privacy_routing_enabled=True,
        allow_remote_llm=True,
        approved_remote_payloads=None,
        auto_public_chat=False,
        llm_base_url="https://api.deepseek.com",
        llm_api_key="fake-ds",
        llm_model="deepseek-v4-flash",
        local_llm_base_url=None,
        local_llm_model=None,
    )
    try:
        res = await client.post(
            "/input",
            data={"message": "按这张数采E现场截图先提取资料"},
            files=[("files", ("site_cap.png", b"png", "image/png"))],
        )
        assert res.status_code == 200
        assert called_with_local == [False]
        assert "已识别南向设备 1 台" in res.json()["chat"]["answer"]
    finally:
        app.dependency_overrides.clear()


def test_oam02_synthetic_formal_debug_zip_and_south_table_invariants():
    from support_agent.services.oam_pack import (
        DevicePlan,
        PlannedDevice,
        build_oam_package,
        build_point_pack_zip,
    )

    backup = _sample_oam_backup_tar()
    hw_model = compile_south_model("SUN2000_5.0.xlsx", _huawei_model_xlsx("5.0"))
    sg_model = compile_south_model("SG_110CX.xlsx", _sungrow_model_xlsx())
    plan_same = DevicePlan(
        devices=[
            PlannedDevice(
                order=1, name="NB01", address=7, power_kw=100.0, model_hint="SUN2000_5.0"
            ),
            PlannedDevice(
                order=2, name="NB02", address=8, power_kw=100.0, model_hint="SUN2000_5.0"
            ),
        ]
    )
    north_missing_ctrl = _make_xlsx(
        [
            ("遥测数据点表", [["", "点号", "信号名称"], ["全站", "0", "A相电压"]]),
            ("遥调数据点表", [["", "点号", "信号名称"], ["全站", "0", "不存在的控制遥调点"]]),
        ]
    )

    # 1. Default vs legacy explicit kwargs produce identical formal & debug packages
    formal_def = build_oam_package(
        base_backup_name="OAM_backup_test.tar.gz",
        base_backup_bytes=backup,
        plan=plan_same,
        uploaded_models=[hw_model],
        kb_models=[],
        north_files=[],
    )
    formal_exp = build_oam_package(
        base_backup_name="OAM_backup_test.tar.gz",
        base_backup_bytes=backup,
        plan=plan_same,
        uploaded_models=[hw_model],
        kb_models=[],
        north_files=[],
        delivery_mode="oam_formal",
        allow_debug_skip=False,
        expected_unmatched_sig=None,
    )
    assert formal_def.delivery_type == "oam_formal"
    assert formal_def.summary == formal_exp.summary
    assert formal_def.unmatched_details == []

    debug_def = build_oam_package(
        base_backup_name="OAM_backup_test.tar.gz",
        base_backup_bytes=backup,
        plan=plan_same,
        uploaded_models=[hw_model],
        kb_models=[],
        north_files=[("north_bad.xlsx", north_missing_ctrl)],
    )
    debug_exp = build_oam_package(
        base_backup_name="OAM_backup_test.tar.gz",
        base_backup_bytes=backup,
        plan=plan_same,
        uploaded_models=[hw_model],
        kb_models=[],
        north_files=[("north_bad.xlsx", north_missing_ctrl)],
        delivery_mode="oam_debug",
        allow_debug_skip=True,
        expected_unmatched_sig="legacy-sig",
    )
    assert debug_def.delivery_type == "oam_debug"
    assert debug_def.summary == debug_exp.summary
    assert debug_def.unmatched_signature == debug_exp.unmatched_signature
    assert any(u["signal_name"] == "不存在的控制遥调点" for u in debug_def.unmatched_details)
    assert "控制类未匹配点" in debug_def.reply_markdown

    # 2. Mixed models with occupied table 2 and hash-suffixed point_source naming
    buf = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(backup), mode="r:gz") as src,
        tarfile.open(fileobj=buf, mode="w:gz") as dst,
    ):
        for m in src.getmembers():
            dst.addfile(m, src.extractfile(m) if m.isfile() else None)
        for name, payload in (
            ("backup/point/2.xml", hw_model.xml_bytes),
            ("backup/point_source/2#.xlsx", hw_model.xlsx_bytes),
        ):
            ti = tarfile.TarInfo(name)
            ti.size = len(payload)
            dst.addfile(ti, io.BytesIO(payload))
    plan_mix = DevicePlan(
        devices=[
            PlannedDevice(
                order=1, name="NB01", address=7, power_kw=100.0, model_hint="SUN2000_5.0"
            ),
            PlannedDevice(order=2, name="NB02", address=8, power_kw=110.0, model_hint="SG_110CX"),
        ]
    )
    mix_res = build_oam_package(
        base_backup_name="OAM_backup_hash.tar.gz",
        base_backup_bytes=buf.getvalue(),
        plan=plan_mix,
        uploaded_models=[hw_model, sg_model],
        kb_models=[],
        north_files=[],
    )
    with tarfile.open(fileobj=io.BytesIO(mix_res.tar_bytes), mode="r:gz") as tf:
        names = set(tf.getnames())
        assert "backup/point/1.xml" in names
        assert "backup/point/2.xml" in names
        assert "backup/point_source/2#.xlsx" in names
        assert "backup/point_source/1#.xlsx" in names
        south = ET.fromstring(tf.extractfile("backup/device/south_device.xml").read())
        assert [(t.findtext("BusiName"), t.findtext("Table")) for t in south.findall("Tag")] == [
            ("NB01", "2"),
            ("NB02", "1"),
        ]

    # 3. Point Pack ZIP writes deduplicated single source workbook & default sub header only
    zip_res = build_point_pack_zip(
        plan=plan_same,
        uploaded_models=[hw_model],
        kb_models=[],
        north_files=[("north_bad.xlsx", north_missing_ctrl)],
    )
    assert zip_res.delivery_type == "point_pack_zip"
    with zipfile.ZipFile(io.BytesIO(zip_res.tar_bytes), "r") as zf:
        assert zf.testzip() is None
        znames = set(zf.namelist())
        assert "south/point/1.xml" in znames
        assert [n for n in znames if n.startswith("south/point_source/")] == [
            "south/point_source/1.xlsx"
        ]
        assert "north/sgcc.yaml" in znames
        assert "north/sgcc_trd.yaml" not in znames
        assert "manifest.json" in znames

    # 4. Duplicate IOA in same channel remains rejected
    north_dup = _make_xlsx(
        [
            (
                "遥测数据点表",
                [
                    ["", "点号", "信号名称", "单位"],
                    ["#1逆变器", "20", "#1逆变器A相电压", "kV"],
                    ["#1逆变器", "20", "#1逆变器B相电压", "kV"],
                ],
            )
        ]
    )
    with pytest.raises(ValueError, match="重复 104 地址"):
        build_oam_package(
            base_backup_name="OAM_backup_test.tar.gz",
            base_backup_bytes=backup,
            plan=plan_same,
            uploaded_models=[hw_model],
            kb_models=[],
            north_files=[("north_dup.xlsx", north_dup)],
        )


async def test_switching_from_sungrow_to_huawei_ranges_matches_sun2000_not_sg():
    from pathlib import Path
    from support_agent.services.oam_models import scan_model_library
    from support_agent.services.oam_pack import (
        DevicePlan,
        PlannedDevice,
        _match_model_for_device,
        build_point_pack_zip,
        extract_device_plan,
    )

    prev_plan = DevicePlan(
        devices=[
            PlannedDevice(
                order=i,
                name=f"NB{i:02d}",
                address=i,
                esn=f"NB{i:02d}",
                esn_assumed=True,
                address_assumed=False,
                power_kw=100.0 if i <= 2 else 110.0,
                model_hint="阳光",
            )
            for i in range(1, 16)
        ]
    )
    plan = await extract_device_plan(
        prompt="再换一下 北向有这个点表 南向设备换成12台华为逆变器 1-4台是60k 5-12是110k 对应的配置你来适当调整",
        image_texts=[],
        device_table_files=[],
        base_devices=[],
        base_algo_exists=False,
        previous_plan=prev_plan,
    )
    assert len(plan.devices) == 12
    assert [d.power_kw for d in plan.devices] == [60.0] * 4 + [110.0] * 8
    assert all(d.model_hint == "华为" for d in plan.devices)

    kb_models = list(scan_model_library(Path("knowledge_base")).values())
    for dev in plan.devices:
        matched = _match_model_for_device(
            dev,
            uploaded_models=[],
            backup_models={},
            kb_models=kb_models,
            force_single_uploaded=False,
        )
        assert "SUN2000" in matched.name.upper()
        assert "SG33" not in matched.source_name and "SG100" not in matched.source_name

    north_path = Path("knowledge_base/数采E/北向主站点表样例/池州380V光伏北向点表-104地址版.xlsx")
    res = build_point_pack_zip(
        plan=plan,
        uploaded_models=[],
        kb_models=kb_models,
        north_files=[(north_path.name, north_path.read_bytes())],
        prompt="华为",
    )
    assert res.tar_bytes
    assert "SUN2000" in res.reply_markdown
    assert "SG33" not in res.reply_markdown


async def test_chizhou_12_huawei_one_step_pending_pack_and_station_ctrl_aliases():
    from pathlib import Path
    from support_agent.services.oam_models import scan_model_library
    from support_agent.services.oam_pack import (
        DevicePlan,
        PlannedDevice,
        build_oam_package,
    )

    kb_models = list(scan_model_library(Path("knowledge_base")).values())
    north_path = Path("knowledge_base/数采E/北向主站点表样例/池州380V光伏北向点表-104地址版.xlsx")
    devs = [
        PlannedDevice(
            order=i,
            name=f"NB{i:02d}",
            address=i,
            esn=f"NB{i:02d}",
            esn_assumed=True,
            address_assumed=False,
            power_kw=60.0 if i <= 4 else 110.0,
            model_hint="华为",
        )
        for i in range(1, 13)
    ]
    res = build_oam_package(
        base_backup_name="sample.tar.gz",
        base_backup_bytes=_sample_oam_backup_tar(),
        plan=DevicePlan(devices=devs),
        uploaded_models=[],
        kb_models=kb_models,
        north_files=[(north_path.name, north_path.read_bytes())],
        prompt="华为",
    )
    assert not res.blocked
    assert res.delivery_type == "oam_debug"
    assert "_OAM_联调_待补点_" in res.filename
    assert res.tar_bytes
    unmatched_names = {u["signal_name"] for u in res.unmatched_details}
    # 1# prefixed station AGC/AVC control points are now auto-matched
    for auto_matched in ("1#AVC投退动作", "1#AGC投退动作", "1#电压目标值", "1#无功目标值", "1#有功目标值"):
        assert auto_matched not in unmatched_names
    assert "待手动补齐未匹配点位" in res.reply_markdown
    assert "控制类未匹配点" in res.reply_markdown
