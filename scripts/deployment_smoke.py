"""Check the authenticated HTTP workflows of an isolated SmartPV deployment."""

import argparse
import csv
import getpass
import io
import json
import os
import uuid
import zipfile
from pathlib import Path

import httpx

POINT_CSV = (
    "信号名称,信号地址,数据类型,北向点号,功能类型\n"
    "电网频率,100,FLOAT,1,遥测\n"
).encode("utf-8-sig")
QUESTION = "逆变器告警怎么排查？"
SYNTHETIC_SOURCE = (
    "部署验收合成资料。逆变器告警怎么排查？核对逆变器本机告警名称和告警时间，"
    "对照同一时间的采集记录。记录设备型号与通信状态，再按对应型号的资料检查。"
).encode()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def smoke(
    base_url: str, username: str, password: str, version: str, ocr_image: Path | None = None,
    *, seed_synthetic: bool = False,
) -> dict:
    results = {}
    with httpx.Client(base_url=base_url, timeout=40, trust_env=False) as client:
        for path in ("/", "/health", "/ready"):
            response = client.get(path).raise_for_status()
            if path != "/":
                require(response.json()["version"] == version, f"{path} version mismatch")
            results[path] = response.status_code

        require(client.get("/sessions").status_code == 401, "Unauthenticated sessions access")
        login = client.post(
            "/auth/login", json={"username": username, "password": password}
        ).raise_for_status().json()
        client.headers["X-CSRF-Token"] = login["csrf_token"]
        if seed_synthetic:
            client.post(
                "/documents",
                files={"file": ("synthetic-pilot.txt", SYNTHETIC_SOURCE, "text/plain")},
            ).raise_for_status()
        request_id = uuid.uuid4().hex
        message = {"message": QUESTION}
        headers = {"X-Request-Id": request_id}
        first = client.post("/input", data=message, headers=headers).raise_for_status().json()
        retry = client.post("/input", data=message, headers=headers).raise_for_status().json()
        require(first == retry, "Retry did not return the original result")
        chat = first["chat"]
        require(bool(chat["answer"]), "Chat did not return an answer")
        if seed_synthetic:
            require(
                chat["status"] == "completed" and bool(chat["citations"]),
                "Expected a grounded answer from the synthetic source",
            )
        session = client.get(f"/sessions/{chat['session_id']}").raise_for_status().json()
        require(len(session["messages"]) == 2, "Chat messages were not stored exactly once")
        results["chat_and_retry"] = chat["status"]

        quiz = client.post(
            "/quiz/analyze",
            data={"recognized_text": "测试题：哪个选项表示电网频率？\nA. Hz\nB. V"},
        ).raise_for_status()
        results["quiz_text"] = quiz.json()["status"]
        if ocr_image is not None:
            upload = client.post(
                "/input", data=message, headers={"X-Request-Id": uuid.uuid4().hex},
                files={"file": ("smoke.png", ocr_image.read_bytes(), "image/png")},
            ).raise_for_status().json()
            require(bool(upload["recognized_text"]), "OCR returned no recognized text")
            results["ocr"] = "recognized"

        parsed = client.post(
            "/point-tables/parse",
            data={"direction": "north"},
            files={"file": ("smoke.csv", POINT_CSV, "text/csv")},
        ).raise_for_status().json()
        require(bool(parsed["points"]), "Point table parse returned no points")
        body = {
            "direction": "north", "fields": {}, "points": parsed["points"],
            "devices": parsed["devices"],
        }
        for output_format in ("csv", "xlsx"):
            exported = client.post(
                "/point-tables/generate", json={**body, "output_format": output_format}
            ).raise_for_status()
            if output_format == "csv":
                rows = list(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))
                require(len(rows) == 2 and len(rows[1]) == 4, "Invalid northbound CSV")
            else:
                with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
                    require("xl/workbook.xml" in archive.namelist(), "Invalid review workbook")
            results[f"point_table_{output_format}"] = exported.status_code
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--version", required=True)
    parser.add_argument("--ocr-image", type=Path, help="Local synthetic PNG with readable text")
    parser.add_argument("--seed-synthetic", action="store_true", help="Only for isolated test data")
    args = parser.parse_args()
    password = os.environ.get("SMARTPV_SMOKE_PASSWORD") or getpass.getpass("Password: ")
    result = smoke(
        args.url, args.username, password, args.version, args.ocr_image,
        seed_synthetic=args.seed_synthetic,
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
