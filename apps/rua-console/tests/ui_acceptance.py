#!/usr/bin/env python3
"""Real-browser acceptance for the RUA / CUA Console (Playwright Chromium headless).

Usage (server must already be running):
    /tmp/ui-check-venv/bin/python apps/rua-console/tests/ui_acceptance.py \
        --base-url http://127.0.0.1:4180

It clicks through every scenario and the CUA/RUA queue case, compares what the
page shows with the JSON responses that the browser actually received from the
local backend, exercises the raw-artifact tabs / copy / download and the
evidence filters, checks 0 console errors, 0 page errors, 0 external requests
and 390px overflow, then writes fresh screenshots to apps/rua-console/screenshots.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

APP_DIR = Path(__file__).resolve().parents[1]
DEFAULT_SHOTS = APP_DIR / "screenshots"

EXPECTED = {
    "table": {
        "outcome": "verified_complete",
        "reason": "goal_verified",
        "actions": ["grasp", "place"],
        "decisions": 2,
        "tool_calls": 2,
        "runtime_states": ["Completed", "Completed"],
        "events": 12,
        "steps": 5,
        "robotrace": {"events": 12, "steps": 5},
        "runtime_zero": False,
    },
    "tray": {
        "outcome": "verified_complete",
        "reason": "goal_verified",
        "actions": [],
        "decisions": 0,
        "tool_calls": 0,
        "runtime_states": [],
        "events": 2,
        "steps": 1,
        "robotrace": {"events": 2, "steps": 1},
        "runtime_zero": True,
    },
    "hidden": {
        "outcome": "no_progress",
        "reason": "repeated_ineffective_action",
        "actions": ["observe"],
        "decisions": 2,
        "tool_calls": 1,
        "runtime_states": ["Completed"],
        "events": 9,
        "steps": 4,
        "robotrace": {"events": 9, "steps": 4},
        "runtime_zero": False,
    },
    "wrong_action": {
        "outcome": "rejected",
        "reason": "precondition_failed",
        "actions": [],
        "decisions": 1,
        "tool_calls": 0,
        "runtime_states": [],
        "events": 4,
        "steps": 2,
        "robotrace": {"events": 4, "steps": 2},
        "runtime_zero": True,
    },
    "claim": {
        "outcome": "rejected",
        "reason": "model_completion_claim_rejected",
        "actions": [],
        "decisions": 1,
        "tool_calls": 0,
        "runtime_states": [],
        "events": 4,
        "steps": 2,
        "robotrace": {"events": 4, "steps": 2},
        "runtime_zero": True,
    },
}

ARTIFACT_KEYS = ["workbench_report", "agent_trace", "det_runtime", "robotrace_report", "perfetto"]


class Acceptance:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        if ok:
            self.passed += 1
            print(f"[PASS] {name}")
        else:
            self.failed += 1
            print(f"[FAIL] {name}{(' — ' + str(detail)) if detail else ''}")

    def eq(self, name: str, got: object, want: object) -> None:
        self.check(name, got == want, f"got={got!r} want={want!r}")


def attach_listeners(page, bucket: dict) -> None:
    def on_console(msg):
        if msg.type == "error":
            bucket["console_errors"].append(msg.text)

    def on_pageerror(err):
        bucket["page_errors"].append(str(err))

    def on_request(req):
        bucket["requests"].append({"method": req.method, "url": req.url, "body": req.post_data})

    def on_requestfailed(req):
        bucket["failed_requests"].append({"url": req.url, "failure": req.failure})

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)
    page.on("request", on_request)
    page.on("requestfailed", on_requestfailed)


def new_bucket() -> dict:
    return {"console_errors": [], "page_errors": [], "requests": [], "failed_requests": []}


def check_network(acc: Acceptance, bucket: dict, base: str, label: str) -> None:
    external = [r["url"] for r in bucket["requests"] if not r["url"].startswith(base + "/") and r["url"] != base]
    acc.eq(f"{label}: 0 console errors", bucket["console_errors"], [])
    acc.eq(f"{label}: 0 page errors", bucket["page_errors"], [])
    acc.eq(f"{label}: 0 external requests", external, [])
    acc.eq(f"{label}: 0 failed requests", bucket["failed_requests"], [])


def wait_idle(page) -> None:
    page.wait_for_function(
        "() => document.getElementById('run-integrated').disabled === false "
        "&& document.getElementById('runbar').getAttribute('aria-busy') === 'false'",
        timeout=30000,
    )


def verify_meta_and_commands(acc: Acceptance, page, payload: dict, scenario: str) -> None:
    acc.eq(f"{scenario}: meta run_id", page.locator("#meta-run-id").inner_text(), payload["run_id"])
    acc.eq(f"{scenario}: meta started_at", page.locator("#meta-started").inner_text(), payload["started_at"])
    acc.eq(
        f"{scenario}: meta duration",
        page.locator("#meta-duration").inner_text(),
        f"{float(payload['duration_ms']):.2f} ms",
    )
    acc.eq(f"{scenario}: meta view", page.locator("#meta-view").inner_text(), f"联动任务 · {scenario}")
    acc.eq(f"{scenario}: meta ok", page.locator("#meta-ok").inner_text(), "ok")
    acc.eq(
        f"{scenario}: report note has run_id", payload["run_id"] in page.locator("#report-view-note").inner_text(), True
    )

    cmds = page.locator("#commands-list .cmd-item")
    acc.eq(f"{scenario}: commands count", cmds.count(), len(payload["commands"]))
    for i, cmd in enumerate(payload["commands"]):
        item = cmds.nth(i)
        acc.eq(f"{scenario}: command[{i}] component", item.get_attribute("data-component"), cmd["component"])
        text = item.inner_text()
        acc.check(f"{scenario}: command[{i}] argv shown", " ".join(cmd["argv"]) in text, text)
        acc.check(f"{scenario}: command[{i}] rc=0 shown", "rc=0" in text, text)


def verify_integrated(acc: Acceptance, page, payload: dict, scenario: str) -> None:
    exp = EXPECTED[scenario]
    wb = payload["workbench"]
    rt = payload["runtime"]
    tr = payload["robotrace"]
    acc.eq(
        f"{scenario}: backend workbench outcome/reason", (wb["outcome"], wb["reason"]), (exp["outcome"], exp["reason"])
    )
    acc.eq(f"{scenario}: backend actions", [s["action_type"] for s in wb["steps"]], exp["actions"])
    acc.eq(
        f"{scenario}: backend decisions/tool_calls",
        (wb["decisions"], wb["tool_calls"]),
        (exp["decisions"], exp["tool_calls"]),
    )
    acc.eq(f"{scenario}: backend runtime states", [r["state"] for r in rt["results"]], exp["runtime_states"])
    acc.eq(
        f"{scenario}: backend robotrace stats", tr["stats"], {"events": exp["events"], "runs": 1, "steps": exp["steps"]}
    )
    acc.eq(f"{scenario}: backend runtime ok/rc", (rt["ok"], rt["returncode"]), (True, 0))
    acc.eq(f"{scenario}: backend artifact keys", sorted(payload["artifacts"].keys()), sorted(ARTIFACT_KEYS))
    acc.check(
        f"{scenario}: backend trace events match artifact",
        len(wb["trace"]["events"])
        == len([line for line in payload["artifacts"]["agent_trace"]["text"].splitlines() if line.strip()]),
    )

    wait_idle(page)
    page.wait_for_selector(f'#workbench-body [data-outcome="{exp["outcome"]}"]')
    page.wait_for_selector(f'#workbench-body [data-reason="{exp["reason"]}"]')
    wait_idle(page)

    # --- 01 Workbench ---
    badge = page.locator("#workbench-body [data-outcome]")
    acc.eq(f"{scenario}: outcome badge", badge.inner_text().strip(), exp["outcome"].upper())
    acc.eq(f"{scenario}: outcome data attr", badge.get_attribute("data-outcome"), exp["outcome"])
    acc.eq(
        f"{scenario}: reason attr",
        page.locator("#workbench-body [data-reason]").get_attribute("data-reason"),
        exp["reason"],
    )
    acc.check(
        f"{scenario}: detail text shown",
        wb["detail"] in page.locator("#workbench-body .detail").inner_text(),
        wb["detail"],
    )
    for key in (
        "decisions",
        "tool_calls",
        "independent_observations",
        "provider_calls",
        "completed",
        "verification_status",
    ):
        want = str(wb[key]).lower() if isinstance(wb[key], bool) else str(wb[key])
        acc.eq(f"{scenario}: metric {key}", page.locator(f'#workbench-body [data-metric="{key}"]').inner_text(), want)

    rows = page.locator("#workbench-body .steps-table tbody tr")
    if wb["steps"]:
        acc.eq(f"{scenario}: steps rows", rows.count(), len(wb["steps"]))
        for i, step in enumerate(wb["steps"]):
            row_text = rows.nth(i).inner_text()
            obs = step["observation_after"]
            for needle in (
                step["action_type"],
                step["execution_state"],
                str(step["succeeded"]).lower(),
                step["target_id"],
            ):
                acc.check(f"{scenario}: step[{i}] shows {needle}", needle in row_text, row_text)
            if obs:
                loc_text = "null" if obs["location"] is None else str(obs["location"])
                acc.check(
                    f"{scenario}: step[{i}] shows observation location/confidence",
                    loc_text in row_text and str(obs["confidence"]) in row_text,
                    row_text,
                )
        acc.check(f"{scenario}: no zero-steps box", page.locator("#workbench-body [data-steps-zero]").count() == 0)
    else:
        acc.eq(f"{scenario}: steps rows", rows.count(), 0)
        zero = page.locator("#workbench-body [data-steps-zero]")
        acc.check(f"{scenario}: 0-dispatch box visible", zero.count() == 1 and zero.is_visible())
        acc.check(
            f"{scenario}: 0-dispatch box states 0 次派发 / steps 为空",
            "0 次派发" in zero.inner_text() and "steps 为空" in zero.inner_text(),
            zero.inner_text(),
        )
        acc.check(f"{scenario}: 0-dispatch box shows reason", exp["reason"] in zero.inner_text(), zero.inner_text())

    obs = wb["observation"]
    obs_text = page.locator("#workbench-body .obs-line").inner_text()

    def obs_text_value(v):
        if v is None:
            return "null"
        if isinstance(v, bool):
            return str(v).lower()
        return str(v)

    acc.check(
        f"{scenario}: independent observation shown",
        all(
            obs_text_value(v) in obs_text
            for v in (obs["target_id"], obs["location"], obs["visible"], obs["confidence"])
        )
        if obs
        else False,
        obs_text,
    )

    trace_rows = page.locator("#workbench-body .trace-table tbody tr")
    expected_groups = len({e["step_id"] for e in wb["trace"]["events"]})
    acc.eq(f"{scenario}: phase trace groups", trace_rows.count(), expected_groups)
    trace_text = page.locator("#workbench-body .trace-table").inner_text()
    acc.check(
        f"{scenario}: phase trace shows phases",
        all(any(e["phase"] in row for e in wb["trace"]["events"]) for row in [trace_text])
        and trace_text.count("step_id") >= 0,
    )

    # --- 02 det-embodied-rt ---
    acc.eq(f"{scenario}: runtime mode tag", page.locator("#runtime-body .mode-tag").inner_text(), "当前查看：联动任务")
    acc.eq(
        f"{scenario}: runtime event rows",
        page.locator("#runtime-body .events-table tbody tr").count(),
        len(rt["events"]),
    )
    acc.eq(
        f"{scenario}: runtime result rows",
        page.locator("#runtime-body .results-table tbody tr").count(),
        len(rt["results"]),
    )
    for i, res in enumerate(rt["results"]):
        chip = page.locator(f'#runtime-body .results-table [data-request-id="{res["request_id"]}"]')
        acc.eq(f"{scenario}: result #{res['request_id']} state", chip.get_attribute("data-state"), res["state"])
        acc.eq(
            f"{scenario}: result #{res['request_id']} cancel_cause",
            chip.get_attribute("data-cancel-cause"),
            res["cancel_cause"],
        )
        row_text = page.locator("#runtime-body .results-table tbody tr").nth(i).inner_text()
        acc.check(
            f"{scenario}: result #{res['request_id']} skill name shown",
            ("未登记" in row_text) or (str(res["request_id"]) in row_text),
            row_text,
        )
    for ev in rt["events"]:
        acc.check(
            f"{scenario}: event kind {ev['kind']} shown",
            page.locator(f'#runtime-body [data-kind="{ev["kind"]}"]').count() >= 1,
        )
    zero_rt = page.locator("#runtime-body [data-runtime-zero]")
    if exp["runtime_zero"]:
        acc.check(f"{scenario}: runtime zero box visible", zero_rt.count() == 1 and zero_rt.is_visible())
        acc.check(
            f"{scenario}: runtime zero box wording",
            "本次没有动作进入运行时（0 requests）" in zero_rt.inner_text(),
            zero_rt.inner_text(),
        )
        acc.eq(f"{scenario}: runtime facts rc", page.locator('#runtime-body [data-fact="rc"] b').inner_text(), "0")
        acc.eq(
            f"{scenario}: runtime facts events", page.locator('#runtime-body [data-fact="events"] b').inner_text(), "0"
        )
        acc.eq(
            f"{scenario}: runtime facts stdin", page.locator('#runtime-body [data-fact="stdin"] b').inner_text(), "0 行"
        )
    else:
        acc.check(f"{scenario}: no runtime zero box", zero_rt.count() == 0)
        acc.eq(
            f"{scenario}: runtime facts events",
            page.locator('#runtime-body [data-fact="events"] b').inner_text(),
            str(len(rt["events"])),
        )
        acc.eq(
            f"{scenario}: runtime facts starts",
            page.locator('#runtime-body [data-fact="starts"] b').inner_text(),
            str(rt["starts"]),
        )
    acc.eq(
        f"{scenario}: runtime facts results",
        page.locator('#runtime-body [data-fact="results"] b').inner_text(),
        str(len(rt["results"])),
    )

    # --- 03 RoboTraceOpt ---
    acc.eq(
        f"{scenario}: robotrace rc",
        page.locator("#robotrace-body [data-rc]").get_attribute("data-rc"),
        str(tr["returncode"]),
    )
    acc.eq(
        f"{scenario}: robotrace rc badge text",
        page.locator("#robotrace-body [data-rc]").inner_text(),
        f"rc={tr['returncode']}",
    )
    for key in ("events", "runs", "steps"):
        acc.eq(
            f"{scenario}: robotrace stat {key}",
            page.locator(f'#robotrace-body [data-stat="{key}"] b').inner_text(),
            str(tr["stats"][key]),
        )
    report_text = page.locator("#robotrace-report").inner_text()
    acc.check(
        f"{scenario}: robotrace report raw text",
        report_text == tr["report"] or report_text == tr["report"].rstrip("\n"),
        "report differs",
    )
    acc.check(
        f"{scenario}: robotrace report has stats line",
        f"events        : {tr['stats']['events']}  runs: {tr['stats']['runs']}  steps: {tr['stats']['steps']}"
        in report_text,
        report_text[:200],
    )
    acc.check(
        f"{scenario}: robotrace missing/scope note",
        "不做因果归因" in page.locator("#robotrace-body").inner_text()
        and "missing" in page.locator("#robotrace-body").inner_text(),
    )

    verify_meta_and_commands(acc, page, payload, scenario)


def run_scenario(acc: Acceptance, page, scenario: str, take_screenshot=None) -> dict:
    page.locator(f'.scenario-option[data-scenario="{scenario}"]').click()
    acc.check(f"{scenario}: radio selected", page.locator(f'input[name="scenario"][value="{scenario}"]').is_checked())
    with page.expect_response(
        lambda r: r.url.endswith("/api/run") and r.request.method == "POST", timeout=30000
    ) as info:
        page.locator("#run-integrated").click()
    resp = info.value
    payload = resp.json()
    acc.check(
        f"{scenario}: real POST /api/run 200 ok",
        resp.status == 200 and payload.get("ok") is True,
        f"status={resp.status}",
    )
    sent = json.loads(resp.request.post_data or "{}")
    acc.eq(f"{scenario}: request body scenario", sent.get("scenario"), scenario)
    verify_integrated(acc, page, payload, scenario)
    if take_screenshot:
        take_screenshot()
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:4180")
    parser.add_argument("--screenshots", type=Path, default=DEFAULT_SHOTS)
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    shots = args.screenshots
    shots.mkdir(parents=True, exist_ok=True)
    acc = Acceptance()
    buckets = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)

        # ---------------- desktop ----------------
        desktop_bucket = new_bucket()
        buckets.append(("desktop", desktop_bucket))
        ctx = browser.new_context(viewport={"width": 1440, "height": 1000}, accept_downloads=True)
        ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
        page = ctx.new_page()
        attach_listeners(page, desktop_bucket)

        with page.expect_response(
            lambda r: r.url.endswith("/api/run") and r.request.method == "POST", timeout=30000
        ) as info:
            page.goto(base + "/", wait_until="domcontentloaded")
        first = info.value
        payload = first.json()
        acc.check(
            "auto-run: POST /api/run 200 ok on load",
            first.status == 200 and payload.get("ok") is True,
            f"status={first.status}",
        )
        acc.eq("auto-run: default scenario table", json.loads(first.request.post_data or "{}").get("scenario"), "table")
        verify_integrated(acc, page, payload, "table")
        page.wait_for_function("document.getElementById('run-state').textContent.startsWith('完成')", timeout=15000)
        acc.check(
            "auto-run: run-state reports complete",
            page.locator("#run-state").get_attribute("data-state") == "ok",
            page.locator("#run-state").inner_text(),
        )

        # health header
        health = page.evaluate("() => fetch('/api/health').then(r => r.json())")
        items = page.locator("#health-list .health-item")
        acc.eq("health: three components", items.count(), 3)
        for i, key in enumerate(("workbench", "det", "robotrace")):
            item = items.nth(i)
            acc.eq(f"health: {key} component attr", item.get_attribute("data-component"), key)
            acc.eq(f"health: {key} true", item.get_attribute("data-ok"), "true")
            acc.check(
                f"health: {key} label shown", health["components"][key]["label"] in item.inner_text(), item.inner_text()
            )
        acc.check(
            "health: meta shows python + ok",
            "health.ok=true" in page.locator("#health-meta").inner_text()
            and health["python"] in page.locator("#health-meta").inner_text(),
        )
        acc.check("masthead: local run statement", "本地运行" in page.locator(".masthead-foot").inner_text())

        # evidence before screenshots of other views
        ev = page.evaluate("() => fetch('/api/evidence').then(r => r.json())")
        acc.eq(
            "evidence: 9 cards from /api/evidence",
            page.locator("#evidence-list details.evidence-item").count(),
            len(ev["cards"]),
        )
        acc.check("evidence: 9 cards", len(ev["cards"]) == 9, str(len(ev["cards"])))
        counts = {}
        for btn in page.locator("#evidence-filters .filter-btn").all():
            counts[btn.get_attribute("data-filter")] = int(btn.locator(".filter-count").inner_text())
        acc.eq("evidence: filter counts", counts, {"all": 9, "verified": 8, "negative": 3, "unverified": 1})
        # expand first card and check archived figures
        first_ev = page.locator("#evidence-list details.evidence-item").first
        first_ev.locator("summary").click()
        first_text = first_ev.inner_text()
        acc.check(
            "evidence: first card expanded shows archived numbers",
            all(n in first_text for n in ("234", "237", "3/3", "REAL-MUJOCO-SMOKE-2026-12-17.md")),
            first_text[:300],
        )
        acc.check(
            "evidence: first card shows caveat + tags",
            "边界" in first_text and "非 Orin" in first_text,
            first_text[:300],
        )

        def evidence_screenshot():
            page.locator('#evidence-filters .filter-btn[data-filter="negative"]').click()
            names = []
            for el in page.locator("#evidence-list details.evidence-item").all():
                if el.get_attribute("hidden") is None:
                    names.append(el.get_attribute("data-id"))
            assert len(names) == 3, names
            first_visible = page.locator(f'#evidence-list details.evidence-item[data-id="{names[0]}"]')
            if first_visible.get_attribute("open") is None:
                first_visible.locator("summary").click()
            page.locator("section.evidence").screenshot(path=str(shots / "04-desktop-evidence.png"))
            page.locator('#evidence-filters .filter-btn[data-filter="all"]').click()
            visible_after = sum(
                1
                for el in page.locator("#evidence-list details.evidence-item").all()
                if el.get_attribute("hidden") is None
            )
            acc.check(
                "evidence: filtering negative -> 3, all -> 9", visible_after == 9, f"visible_after={visible_after}"
            )
            acc.check("evidence: screenshot saved", (shots / "04-desktop-evidence.png").is_file())

        # verify doc links resolve with HTTP 200 via browser request context
        doc_links = "#evidence-docs a, .footer-links a, .ev-link a, .doc-link a"
        hrefs = page.evaluate(
            f"() => Array.from(document.querySelectorAll('{doc_links}')).map(a => a.getAttribute('href'))"
        )
        resolved = page.evaluate(f"() => Array.from(document.querySelectorAll('{doc_links}')).map(a => a.href)")
        broken = []
        for href, abs_url in zip(hrefs, resolved, strict=True):
            resp = ctx.request.get(abs_url)
            if resp.status != 200:
                broken.append((href, resp.status))
        acc.check(
            f"docs/footer: all {len(hrefs)} relative links return 200", len(hrefs) >= 12 and not broken, str(broken)
        )

        # raw artifact tabs / copy / download on the default table run
        artifacts = payload["artifacts"]
        tabs = page.locator('#artifact-tabs [role="tab"]')
        acc.eq("raw: 5 artifact tabs", tabs.count(), 5)
        acc.eq(
            "raw: default tab is agent_trace",
            page.locator("#artifact-text").get_attribute("data-artifact"),
            "agent_trace",
        )
        acc.check(
            "raw: default pre is agent trace text",
            page.locator("#artifact-text").inner_text() == artifacts["agent_trace"]["text"],
        )
        seen_texts = []
        for key in ARTIFACT_KEYS:
            btn = page.locator(f'#artifact-tabs [data-artifact="{key}"]')
            acc.eq(f"raw: tab {key} exists", btn.count(), 1)
            if not btn.count():
                continue
            btn.click()
            page.wait_for_function(
                "(key) => document.getElementById('artifact-text').getAttribute('data-artifact') === key", arg=key
            )
            text = page.locator("#artifact-text").inner_text()
            acc.eq(f"raw: {key} content matches backend text", text, artifacts[key]["text"])
            acc.eq(f"raw: {key} aria-selected", btn.get_attribute("aria-selected"), "true")
            acc.check(
                f"raw: {key} filename shown",
                artifacts[key]["filename"] in page.locator("#artifact-file").inner_text(),
                page.locator("#artifact-file").inner_text(),
            )
            seen_texts.append(text)
        acc.eq("raw: 5 distinct artifact texts", len(set(seen_texts)), 5)

        # copy on agent_trace
        page.locator('#artifact-tabs [data-artifact="agent_trace"]').click()
        page.wait_for_function(
            "() => document.getElementById('artifact-text').getAttribute('data-artifact') === 'agent_trace'"
        )
        page.locator("#copy-artifact").click()
        page.wait_for_function("document.getElementById('copy-status').dataset.state === 'ok'", timeout=5000)
        status = page.locator("#copy-status").inner_text()
        acc.check(
            "copy: status reports copied filename/chars",
            "已复制" in status and artifacts["agent_trace"]["filename"] in status,
            status,
        )
        try:
            clip = page.evaluate("() => navigator.clipboard.readText()")
        except Exception as exc:  # noqa: BLE001
            clip = None
            acc.check("copy: clipboard readback", False, str(exc))
        if clip is not None:
            acc.check(
                "copy: clipboard equals backend agent trace",
                clip == artifacts["agent_trace"]["text"],
                f"len={len(clip)}",
            )

        # download on agent_trace
        with page.expect_download(timeout=10000) as dl_info:
            page.locator("#download-artifact").click()
        download = dl_info.value
        acc.eq("download: suggested filename", download.suggested_filename, artifacts["agent_trace"]["filename"])
        dl_path = download.path()
        dl_text = Path(dl_path).read_text(encoding="utf-8") if dl_path else ""
        acc.eq("download: blob bytes equal backend agent trace", dl_text, artifacts["agent_trace"]["text"])
        acc.check(
            "download: status updated",
            "已触发下载" in page.locator("#copy-status").inner_text(),
            page.locator("#copy-status").inner_text(),
        )

        # screenshot 01 desktop default table (full page, freshly loaded table run)
        page.screenshot(path=str(shots / "01-desktop-table.png"), full_page=True)
        acc.check("screenshot: 01-desktop-table.png saved", (shots / "01-desktop-table.png").is_file())

        # ---------------- queue case ----------------
        # make sure selecting a scenario does not fire a request until the main button is clicked
        api_before = len([r for r in desktop_bucket["requests"] if "/api/" in r["url"] and r["method"] == "POST"])
        page.locator('.scenario-option[data-scenario="hidden"]').click()
        page.wait_for_timeout(150)
        api_after = len([r for r in desktop_bucket["requests"] if "/api/" in r["url"] and r["method"] == "POST"])
        acc.eq("scenarios: selecting a radio does not auto-fire a request", api_after, api_before)

        with page.expect_response(
            lambda r: r.url.endswith("/api/runtime/run") and r.request.method == "POST", timeout=30000
        ) as info:
            page.locator("#run-queue").click()
        qresp = info.value
        q = qresp.json()
        acc.check(
            "queue: real POST /api/runtime/run 200 ok",
            qresp.status == 200 and q.get("ok") is True,
            f"status={qresp.status}",
        )
        acc.eq("queue: request body scenario", json.loads(qresp.request.post_data or "{}").get("scenario"), "cua-rua")
        acc.eq(
            "queue: backend summary",
            q["summary"],
            {"cua_request": "Completed", "rua_canceled": "Canceled", "rua_next": "Completed"},
        )
        acc.eq(
            "queue: backend states/cancel causes",
            [(r["request_id"], r["state"], r["cancel_cause"]) for r in q["results"]],
            [(1, "Completed", "None"), (2, "Canceled", "User"), (3, "Completed", "None")],
        )
        kinds = [e["kind"] for e in q["events"]]
        acc.check(
            "queue: backend events include duplicate/cancel confirmation",
            all(k in kinds for k in ("RejectedDuplicate", "CancelRequested", "CancelDelivered", "Canceled")),
            str(kinds),
        )
        acc.eq("queue: backend events count", len(q["events"]), 12)

        wait_idle(page)
        page.wait_for_selector("#runtime-body .mode-tag")
        acc.eq("queue: runtime mode tag", page.locator("#runtime-body .mode-tag").inner_text(), "当前查看：队列用例")
        acc.check(
            "queue: meta view",
            page.locator("#meta-view").inner_text() == "队列用例 · cua-rua",
            page.locator("#meta-view").inner_text(),
        )
        acc.eq("queue: meta started", page.locator("#meta-started").inner_text(), q["started_at"])
        acc.eq("queue: meta duration", page.locator("#meta-duration").inner_text(), f"{float(q['duration_ms']):.2f} ms")
        acc.check(
            "queue: meta run_id marked unavailable",
            "不返回 run_id" in page.locator("#meta-run-id").inner_text(),
            page.locator("#meta-run-id").inner_text(),
        )
        acc.check(
            "queue: report note says queue view",
            "当前查看：队列用例" in page.locator("#report-view-note").inner_text(),
            page.locator("#report-view-note").inner_text(),
        )
        acc.check(
            "queue: 01 placeholder visible", page.locator('#workbench-body [data-unavailable="workbench"]').is_visible()
        )
        acc.check(
            "queue: 03 placeholder visible", page.locator('#robotrace-body [data-unavailable="robotrace"]').is_visible()
        )
        acc.eq("queue: 02 events rows", page.locator("#runtime-body .events-table tbody tr").count(), len(q["events"]))
        acc.eq("queue: 02 results rows", page.locator("#runtime-body .results-table tbody tr").count(), 3)
        for res in q["results"]:
            chip = page.locator(f'#runtime-body .results-table [data-request-id="{res["request_id"]}"]')
            acc.eq(f"queue: result #{res['request_id']} state", chip.get_attribute("data-state"), res["state"])
            acc.eq(
                f"queue: result #{res['request_id']} cancel_cause",
                chip.get_attribute("data-cancel-cause"),
                res["cancel_cause"],
            )
        chip2 = page.locator('#runtime-body .results-table [data-request-id="2"]')
        acc.eq(
            "queue: result #2 shows Canceled + User",
            (chip2.get_attribute("data-state"), chip2.get_attribute("data-cancel-cause")),
            ("Canceled", "User"),
        )
        acc.eq(
            "queue: result #1 Completed",
            page.locator('#runtime-body .results-table [data-request-id="1"]').get_attribute("data-state"),
            "Completed",
        )
        acc.eq(
            "queue: result #3 Completed",
            page.locator('#runtime-body .results-table [data-request-id="3"]').get_attribute("data-state"),
            "Completed",
        )
        for kind in ("RejectedDuplicate", "CancelRequested", "CancelDelivered", "Canceled", "Completed"):
            acc.check(
                f"queue: event kind {kind} shown", page.locator(f'#runtime-body [data-kind="{kind}"]').count() >= 1
            )
        for key in ("summary-cua-request", "summary-rua-canceled", "summary-rua-next"):
            acc.check(f"queue: fact {key} shown", page.locator(f'#runtime-body [data-fact="{key}"] b').count() == 1)
        acc.eq(
            "queue: summary.cua_request",
            page.locator('#runtime-body [data-fact="summary-cua-request"] b').inner_text(),
            "Completed",
        )
        acc.eq(
            "queue: summary.rua_canceled",
            page.locator('#runtime-body [data-fact="summary-rua-canceled"] b').inner_text(),
            "Canceled",
        )
        acc.eq(
            "queue: summary.rua_next",
            page.locator('#runtime-body [data-fact="summary-rua-next"] b').inner_text(),
            "Completed",
        )
        acc.eq("queue: facts events", page.locator('#runtime-body [data-fact="events"] b').inner_text(), "12")
        acc.eq(
            "queue: stdin line count",
            page.locator('#runtime-body [data-fact="stdin"] b').inner_text(),
            f"{len(q['command_lines'])} 行",
        )

        acc.eq("queue: one artifact tab", page.locator('#artifact-tabs [role="tab"]').count(), 1)
        acc.eq(
            "queue: active artifact det_runtime",
            page.locator("#artifact-text").get_attribute("data-artifact"),
            "det_runtime",
        )
        acc.eq(
            "queue: raw det runtime equals backend",
            page.locator("#artifact-text").inner_text(),
            q["artifacts"]["det_runtime"]["text"],
        )
        acc.eq("queue: command count", page.locator("#commands-list .cmd-item").count(), 1)
        acc.check("queue: det command rc=0 shown", "rc=0" in page.locator("#commands-list").inner_text())
        acc.check(
            "queue: stdin command_lines listed",
            all(line in page.locator("#commands-list").inner_text() for line in q["command_lines"]),
        )
        # artifact tabs in queue view should not leak the previous table artifacts
        acc.check(
            "queue: only det runtime artifact in raw list",
            page.locator('#artifact-tabs [data-artifact="agent_trace"]').count() == 0,
        )
        page.screenshot(path=str(shots / "02-desktop-queue-cua-rua.png"), full_page=True)
        acc.check("screenshot: 02-desktop-queue-cua-rua.png saved", (shots / "02-desktop-queue-cua-rua.png").is_file())

        # ---------------- all five linked scenarios through real clicks ----------------
        taken_fault = {"done": False}

        def fault_shot():
            if not taken_fault["done"]:
                page.locator(".report").screenshot(path=str(shots / "03-desktop-fault-claim.png"))
                taken_fault["done"] = True
                acc.check(
                    "screenshot: 03-desktop-fault-claim.png saved", (shots / "03-desktop-fault-claim.png").is_file()
                )

        for scenario in ("table", "tray", "hidden", "wrong_action", "claim"):
            run_scenario(acc, page, scenario, take_screenshot=fault_shot if scenario == "claim" else None)

        # make sure the run-state and console errors are still clean after all clicks
        acc.check(
            "desktop: run-state complete after all scenarios",
            page.locator("#run-state").get_attribute("data-state") == "ok",
            page.locator("#run-state").inner_text(),
        )
        evidence_screenshot()

        # external requests & errors for the desktop context
        check_network(acc, desktop_bucket, base, "desktop")

        # ---------------- mobile 390px ----------------
        mobile_bucket = new_bucket()
        buckets.append(("mobile", mobile_bucket))
        mctx = browser.new_context(
            viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True
        )
        mpage = mctx.new_page()
        attach_listeners(mpage, mobile_bucket)
        with mpage.expect_response(
            lambda r: r.url.endswith("/api/run") and r.request.method == "POST", timeout=30000
        ) as minfo:
            mpage.goto(base + "/", wait_until="domcontentloaded")
        mp = minfo.value.json()
        mpage.wait_for_selector(f'#workbench-body [data-outcome="{mp["workbench"]["outcome"]}"]')
        mpage.wait_for_selector(f'#workbench-body [data-reason="{mp["workbench"]["reason"]}"]')
        wait_idle(mpage)
        acc.eq(
            "mobile: auto table outcome",
            mpage.locator("#workbench-body [data-outcome]").inner_text().strip(),
            "VERIFIED_COMPLETE",
        )
        mpage.wait_for_function("document.getElementById('run-state').textContent.startsWith('完成')")
        dims = mpage.evaluate(
            """() => ({
              doc: document.documentElement.scrollWidth,
              body: document.body.scrollWidth,
              win: window.innerWidth,
              height: document.documentElement.scrollHeight
            })"""
        )
        acc.check(
            "mobile: 390px no horizontal overflow (table view)",
            dims["doc"] <= dims["win"] and dims["body"] <= dims["win"],
            str(dims),
        )
        acc.check("mobile: viewport width is 390", dims["win"] == 390, str(dims))

        # collect any overflowing visible boxes outside scroll containers
        offenders = mpage.evaluate(
            """() => {
              const vw = window.innerWidth;
              const bad = [];
              for (const el of document.querySelectorAll('main *, header *, footer *')) {
                if (el.closest('.artifact-pre, .report-pre, .tabs, .table-wrap, .cmd-argv, .stdin-details')) continue;
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.right > vw + 1) {
                  bad.push({tag: el.tagName, cls: el.className, right: Math.round(r.right)});
                }
              }
              return bad.slice(0, 12);
            }"""
        )
        acc.eq("mobile: no visible element extends past 390px", offenders, [])
        mpage.evaluate("window.scrollTo(0, 0)")
        mpage.screenshot(path=str(shots / "05-mobile-390-table.png"))
        acc.check("screenshot: 05-mobile-390-table.png saved", (shots / "05-mobile-390-table.png").is_file())

        # mobile report crop (runtime + robotrace) for legibility, then queue view overflow check
        mpage.locator("#phase-runtime").scroll_into_view_if_needed()
        mpage.locator("#phase-runtime").screenshot(path=str(shots / "06-mobile-390-runtime.png"))
        acc.check("screenshot: 06-mobile-390-runtime.png saved", (shots / "06-mobile-390-runtime.png").is_file())
        with mpage.expect_response(
            lambda r: r.url.endswith("/api/runtime/run") and r.request.method == "POST", timeout=30000
        ) as mqinfo:
            mpage.locator("#run-queue").click()
        mq = mqinfo.value.json()
        mpage.wait_for_function("document.getElementById('run-queue').disabled === false")
        mpage.wait_for_selector('#runtime-body [data-kind="CancelRequested"]')
        mdims = mpage.evaluate(
            """() => ({
              doc: document.documentElement.scrollWidth,
              body: document.body.scrollWidth,
              win: window.innerWidth
            })"""
        )
        acc.check(
            "mobile: 390px no horizontal overflow (queue view)",
            mdims["doc"] <= mdims["win"] and mdims["body"] <= mdims["win"],
            str(mdims),
        )
        acc.eq(
            "mobile: queue view result rows",
            mpage.locator("#runtime-body .results-table tbody tr").count(),
            len(mq["results"]),
        )
        check_network(acc, mobile_bucket, base, "mobile")
        mctx.close()

        # desktop clipboard/download already validated; close desktop
        ctx.close()
        browser.close()

    print(f"\nui_acceptance: {'ALL PASS' if acc.failed == 0 else 'FAILED'} ({acc.passed} passed, {acc.failed} failed)")
    return 0 if acc.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
