import http from "k6/http";
import { fail } from "k6";
import { Rate } from "k6/metrics";
import { scenario } from "k6/execution";

const baseUrl = (__ENV.SMARTPV_TEST_URL || "").replace(/\/$/, "");
const profile = __ENV.SMARTPV_LOAD_PROFILE || "smoke";
if (!["smoke", "steady", "burst"].includes(profile)) throw new Error("Unknown load profile");
if (!baseUrl || !__ENV.SMARTPV_TEST_ACCOUNTS || !__ENV.SMARTPV_TEST_PNG) {
    throw new Error("Supply a test URL, synthetic account file and synthetic PNG");
}
const accounts = JSON.parse(open(__ENV.SMARTPV_TEST_ACCOUNTS));
const picture = open(__ENV.SMARTPV_TEST_PNG, "b");
const failures = new Rate("smartpv_failures");
const busy = new Rate("smartpv_busy");
const profiles = {
    smoke: { rate: 1, duration: "20s", preAllocatedVUs: 5, maxVUs: 10 },
    steady: { rate: 5, duration: "60m", preAllocatedVUs: 50, maxVUs: 150 },
    burst: { rate: 30, duration: "10s", preAllocatedVUs: 300, maxVUs: 300 },
};

export const options = {
    discardResponseBodies: true,
    setupTimeout: "5m",
    scenarios: {
        mixed: { executor: "constant-arrival-rate", timeUnit: "1s", ...profiles[profile] },
    },
    thresholds: {
        smartpv_failures: ["rate<0.01"],
        dropped_iterations: ["count==0"],
        ...(profile !== "burst" && {
            smartpv_busy: ["rate==0"],
            "http_req_duration{operation:history}": ["p(95)<1000"],
            "http_req_duration{operation:chat}": ["p(95)<15000"],
        }),
    },
};

export function setup() {
    const expected = profile === "smoke" ? 1 : 30;
    if (!Array.isArray(accounts) || accounts.length < expected || accounts.length > 30) {
        fail(`Provide ${expected} to 30 dedicated test accounts`);
    }
    if (new Set(accounts.map((account) => account.username)).size !== accounts.length) {
        fail("Test account names must be distinct");
    }
    const users = accounts.map((account) => {
        const login = http.post(`${baseUrl}/auth/login`, JSON.stringify(account), {
            headers: { "Content-Type": "application/json" },
            tags: { operation: "setup_login" },
            responseType: "text",
            redirects: 0,
        });
        if (login.status !== 200 || login.json("role") !== "user") {
            fail(`Test user login failed (${login.status}). Use staged, non-admin accounts.`);
        }
        const token = login.cookies.smartpv_session[0].value;
        const csrf = login.json("csrf_token");
        const sessions = Array.from({ length: profile === "smoke" ? 1 : 10 }, () => {
            const created = http.post(`${baseUrl}/sessions`, null, {
                headers: { Cookie: `smartpv_session=${token}`, "X-CSRF-Token": csrf },
                tags: { operation: "setup_session" },
                responseType: "text",
                redirects: 0,
            });
            if (created.status !== 201) fail(`Could not create a test session (${created.status})`);
            return created.json("id");
        });
        return { token, csrf, sessions };
    });
    return { users, runId: String(Date.now()) };
}

export default function ({ users, runId }) {
    const index = scenario.iterationInTest;
    const user = users[index % users.length];
    const headers = {
        Cookie: `smartpv_session=${user.token}`,
        "X-CSRF-Token": user.csrf,
        "X-Request-Id": `load-${runId}-${index}`,
    };
    const bucket = ((index % users.length) + Math.floor(index / users.length)) % 20;
    const operation = bucket < 12 ? "chat" : bucket < 15 ? "history"
        : bucket < 18 ? "ocr" : "export";
    const params = { headers, tags: { operation }, redirects: 0, timeout: "135s" };
    let response;
    if (operation === "history") {
        response = http.get(`${baseUrl}/sessions?limit=10`, params);
    } else if (operation === "export") {
        headers["Content-Type"] = "application/json";
        response = http.post(`${baseUrl}/point-tables/generate`, JSON.stringify({
            direction: "north", output_format: "xlsx",
            points: [{ name: "电网频率", north_address: "1", function: "遥测" }],
        }), params);
    } else {
        const body = {
            message: "逆变器告警怎么排查？",
            session_id: user.sessions[Math.floor(index / users.length) % user.sessions.length],
        };
        if (operation === "ocr") body.file = http.file(picture, "pilot.png", "image/png");
        response = http.post(`${baseUrl}/input`, body, params);
    }
    const limited = response.status === 429 || response.status === 503;
    busy.add(limited, { operation });
    failures.add(response.status !== 200 && !(profile === "burst" && limited), { operation });
}

export function teardown() {
    if (http.get(`${baseUrl}/ready`, { redirects: 0, tags: { operation: "readiness" } }).status !== 200) {
        fail("Service did not recover after the load profile");
    }
}
