"""Run a loopback-only capacity baseline and backup drill on fresh synthetic data."""

import argparse
import asyncio
import hashlib
import json
import math
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
QUESTION = "逆变器告警怎么排查？"
SOURCE = (
    "压测合成验收资料。逆变器告警怎么排查？核对本机告警名称、发生时间和通信状态，"
    "再对照同一时点的采集记录。确认设备型号后查对应手册。"
).encode()
PROFILES = {
    "smoke": (1, 20),
    "steady-short": (5, 120),
    "steady": (5, 3600),
    "burst": (30, 10),
}


def isolated_env(state, local_model):
    inherited = {
        key: os.environ[key] for key in ("PATH", "HOME", "SYSTEMROOT") if key in os.environ
    }
    return {
        **inherited, "PYTHONPATH": str(ROOT / "src"), "APP_ENV": "development",
        "DATABASE_URL": "sqlite+aiosqlite:///" + (state / "synthetic.db").as_posix(),
        "CONFIRMATION_SECRET": secrets.token_urlsafe(32), "AUTH_ENABLED": "true",
        "KNOWLEDGE_ACCESS_ENABLED": "true", "PRIVACY_ROUTING_ENABLED": "true",
        "APPROVED_REMOTE_PAYLOADS": "[]", "ALLOW_REMOTE_LLM": "false",
        "AUTO_PUBLIC_CHAT": "false", "AUTOMATIC_BACKUP_ENABLED": "false",
        "RATE_LIMIT_REQUESTS": "60", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
        "LOCAL_LLM_BASE_URL": "http://127.0.0.1:8001/v1" if local_model else "",
        "LOCAL_LLM_MODEL": "qwen3-8b" if local_model else "",
    }


async def ready(client, process, state):
    database = str(state / "synthetic.db")
    instance = hashlib.sha256(database.encode()).hexdigest()[:16]
    for _ in range(60):
        if process.poll() is not None:
            raise RuntimeError("Synthetic server stopped. Check server.log.")
        try:
            response = await client.get("/ready", timeout=1)
            if response.is_success:
                if response.json().get("instance") != instance:
                    raise RuntimeError("Port is already serving a different SmartPV instance")
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(1)
    raise RuntimeError("Synthetic server readiness timed out")


async def login(client, username, password):
    started = time.monotonic()
    response = (await client.post(
        "/auth/login", json={"username": username, "password": password}
    )).raise_for_status()
    return {
        "Cookie": "smartpv_session=" + response.cookies["smartpv_session"],
        "X-CSRF-Token": response.json()["csrf_token"],
    }, time.monotonic() - started


async def seed(client, admin_password, count):
    admin, _ = await login(client, "admin", admin_password)
    doc = (await client.post(
        "/documents", headers=admin,
        files={"file": ("synthetic-pilot.md", SOURCE, "text/markdown")},
    )).raise_for_status().json()
    users, handles, timings = [], [], []
    for index in range(count):
        username = f"synthetic-user-{index:02}"
        users.append(username)
        credentials = (await client.post(
            "/admin/users", headers=admin, json={"username": username}
        )).raise_for_status().json()
        headers, elapsed = await login(client, username, credentials["initial_password"])
        timings.append(elapsed)
        sessions = [
            (await client.post("/sessions", headers=headers)).raise_for_status().json()["id"]
            for _ in range(10)
        ]
        handles.append((headers, sessions))
    (await client.put(
        f"/admin/documents/{doc['id']}/access", headers=admin, json={"usernames": users}
    )).raise_for_status()
    return admin, handles, stats(timings)


def stats(values):
    values = sorted(values)
    if not values:
        return {}
    return {
        f"p{percent}": round(values[max(0, math.ceil(len(values) * percent / 100) - 1)] * 1000, 1)
        for percent in (50, 95, 99)
    }


async def mixed_workload(client, users, image, profile):
    rate, duration = PROFILES[profile]
    started = time.monotonic()
    run_id = secrets.token_hex(8)
    pending, outcomes = set(), []
    dropped = 0

    async def request(index):
        user, sessions = users[index % len(users)]
        session = sessions[(index // len(users)) % len(sessions)]
        group = (index % len(users) + index // len(users)) % 20
        operation = "chat" if group < 12 else "history" if group < 15 else "ocr"
        if group >= 18:
            operation = "export"
        headers = {**user, "X-Request-Id": f"pilot-{run_id}-{index}"}
        opened = time.monotonic()
        try:
            if operation == "history":
                response = await client.get("/sessions?limit=10", headers=headers)
            elif operation == "export":
                response = await client.post("/point-tables/generate", headers=headers, json={
                    "direction": "north", "output_format": "xlsx",
                    "points": [{"name": "电网频率", "north_address": "1", "function": "遥测"}],
                })
            else:
                fields = {"message": QUESTION, "session_id": session}
                files = (
                    {"file": ("synthetic.png", image, "image/png")} if operation == "ocr" else None
                )
                response = await client.post("/input", data=fields, files=files, headers=headers)
            status = str(response.status_code)
            if response.is_success and operation in {"chat", "ocr"}:
                result = response.json()
                if operation == "chat" and not result["chat"]["citations"]:
                    status = "no_citation"
                if operation == "ocr" and not result["recognized_text"]:
                    status = "no_ocr_text"
        except httpx.TransportError:
            status = "transport_error"
        except (KeyError, TypeError, ValueError):
            status = "invalid_response"
        outcomes.append((operation, status, time.monotonic() - opened))

    for index in range(rate * duration):
        await asyncio.sleep(max(0, started + index / rate - time.monotonic()))
        if len(pending) >= 300:
            dropped += 1
            continue
        task = asyncio.create_task(request(index))
        pending.add(task)
        task.add_done_callback(pending.discard)
    if pending:
        await asyncio.gather(*pending)
    groups = {}
    for operation in ("chat", "history", "ocr", "export"):
        rows = [(code, elapsed) for name, code, elapsed in outcomes if name == operation]
        groups[operation] = {
            "statuses": dict(Counter(code for code, _ in rows)),
            "all_latency_ms": stats([elapsed for _, elapsed in rows]),
            "ok_latency_ms": stats([elapsed for code, elapsed in rows if code == "200"]),
        }
    return {
        "scheduled": rate * duration, "duration_seconds": duration,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "dropped": dropped, "operations": groups,
    }


async def recovery(client, admin, state, account_count):
    started = time.monotonic()
    archive = (await client.post("/admin/backups", headers=admin)).raise_for_status().json()
    result = (await client.post(
        f"/admin/backups/{archive['name']}/verify", headers=admin
    )).raise_for_status().json()
    recovered = Path(result["restored_database"]).resolve()
    if not recovered.is_relative_to(state / ".backups" / "restore-checks"):
        raise RuntimeError("Restore path escaped the isolated run directory")
    with sqlite3.connect(recovered.as_uri() + "?mode=ro", uri=True) as db:
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        grants = db.execute("SELECT count(*) FROM document_access_grants").fetchone()[0]
        sessions = db.execute("SELECT count(*) FROM login_sessions").fetchone()[0]
    source_name = hashlib.sha256(SOURCE).hexdigest() + ".md"
    source = recovered.parent / "knowledge_base" / "imports" / source_name
    if integrity != "ok" or grants != account_count or sessions or source.read_bytes() != SOURCE:
        raise RuntimeError("Recovered data, grants or source did not match synthetic fixtures")
    return {
        "seconds": round(time.monotonic() - started, 2), "integrity": integrity,
        "document_grants": grants, "source_verified": True, "counts": result["counts"],
        "restored_login_sessions": sessions,
    }


async def run(args):
    state = args.output_dir.resolve()
    state.mkdir(mode=0o700)
    env = isolated_env(state, args.local_model)
    initialized = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "create_admin.py"), "--generate"],
        cwd=state, env={**env, "SUPPORT_AGENT_DATA_DIR": str(state)},
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    password = initialized.stdout.splitlines()[-1].split("：", 1)[1]
    image_path = state / "synthetic.png"
    image = Image.new("RGB", (700, 160), "white")
    ImageDraw.Draw(image).text(
        (20, 30), "SMARTPV TEST 123", font=ImageFont.load_default(size=48), fill="black"
    )
    image.save(image_path)
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=135,
        limits=httpx.Limits(max_connections=300, max_keepalive_connections=100),
    ) as client:
        with (state / "server.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "support_agent.main:app",
                 "--host", "127.0.0.1", "--port", str(args.port)],
                cwd=state, env=env, stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                await ready(client, process, state)
                count = 5 if args.profile == "smoke" else 30
                admin, users, login_stats = await seed(client, password, count)
                load = await mixed_workload(client, users, image_path.read_bytes(), args.profile)
                report = {
                    "profile": args.profile, "accounts": count, "storage": "sqlite",
                    "generator": "qwen3-8b" if args.local_model else "local_retrieval_only",
                    "login_ms": login_stats,
                    "load": load,
                    "ready_after_load": (await client.get("/ready")).is_success,
                    "restore": await recovery(client, admin, state, count),
                }
                (state / "report.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                print(json.dumps(report, ensure_ascii=False))
            finally:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True, help="New, nonexistent directory")
    parser.add_argument("--port", type=int, default=8002)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--local-model", action="store_true")
    args = parser.parse_args()
    if not 8002 <= args.port <= 8099:
        parser.error("Select an isolated loopback port between 8002 and 8099")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
