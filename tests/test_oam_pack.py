"""Tests for SmartLogger E (iCleanLogger) multi-vendor OAM pack builder and chat /input flow."""

from __future__ import annotations

import io
import json
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from xml.sax.saxutils import escape

from support_agent.services.oam_models import compile_south_model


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
