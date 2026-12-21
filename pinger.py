#!/usr/bin/env python3
"""External keep-alive pinger for instabox free-plan sandbox (runs in GitHub Actions).

Env: INSTABOX_API_KEY (secret), INSTABOX_MACHINE_ID (optional), INSTABOX_SERVER (optional).

Strategy (from https://instabox.sh/docs/machines/auto-pause.md):
  - free plan: idle pause fixed at 30 min; max run starts at 120 min, grows with use up to 480.
  - an exec counts as "use" -> extends the run.
  - a manual suspend/resume ENDS the run with no cooldown owed -> the max-run-in-a-row
    counter resets, new run starts at 120 min. So we pre-empt the max-run wall by
    cycling suspend+resume before it is reached.
  - if the machine already paused on max-run, wait for cooldownUntil, then resume.
Exit: 0 ok/noop/pre-empt done, 20 = waiting cooldown, 30 = error.
(A successful pre-empt is a normal outcome, so it exits 0 and the run stays green.)
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

SERVER = (os.environ.get("INSTABOX_SERVER") or "https://api.instabox.sh").rstrip("/")
KEY = os.environ.get("INSTABOX_API_KEY", "").strip()
MID = os.environ.get("INSTABOX_MACHINE_ID", "").strip() or "m_agq7dhmugq4iqegyynftbom4m4"

# suspend+resume when this many seconds or less remain before the run's max.
PREEMPT_WINDOW = 60 * 60


def api(method, path, body=None, idem=None, timeout=60):
    headers = {"X-API-Key": KEY, "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if idem:
        headers["Idempotency-Key"] = idem
    req = urllib.request.Request(SERVER + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw or b"{}") if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = {"raw": raw[:200].decode(errors="replace")}
        payload["_status"] = e.code
        return e.code, payload
    except (urllib.error.URLError, TimeoutError) as e:
        return 0, {"_error": str(e)[:160]}


def parse(ts):
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def main():
    if not KEY:
        print("pinger: INSTABOX_API_KEY missing")
        return 30
    now = time.time()
    st, m = api("GET", "/v1/machines/" + MID)
    if st != 200:
        print("pinger: GET failed status=%s err=%s" % (st, m.get("code") or m.get("_error") or ""))
        return 30

    state = m.get("state")
    cool = parse(m.get("cooldownUntil"))
    started = parse(m.get("runStartedAt"))
    limit = m.get("maxRunMinutes") or 0
    left = int(cool - now) if cool else 0
    run_left = int(started + limit * 60 - now) if (started and limit) else None

    print("state=%s maxRunMinutes=%s runStartedAt=%s run_left_s=%s cooldown_until=%s cooldown_left_s=%s"
          % (state, limit, m.get("runStartedAt"), run_left, m.get("cooldownUntil"), max(0, left)))

    if state == "running":
        if run_left is not None and 0 <= run_left <= PREEMPT_WINDOW:
            # Pre-empt the max-run wall: manual suspend ends the run with no cooldown owed,
            # so the max-run-in-a-row counter resets. Then resume immediately.
            st1, _ = api("POST", "/v1/machines/%s/suspend" % MID, {}, idem="preempt-s-%d" % now)
            print("suspend -> %s" % st1)
            if st1 not in (200, 202, 204):
                return 30
            for attempt in range(6):
                time.sleep(10)
                st2, p2 = api("GET", "/v1/machines/" + MID)
                if st2 == 200 and p2.get("state") in ("suspended", "paused"):
                    break
            st3, p3 = api("POST", "/v1/machines/%s/resume" % MID, {}, idem="preempt-r-%d" % now)
            print("resume -> %s %s" % (st3, p3.get("code") or ""))
            print("pre-empt done, run counter reset")
            return 0 if st3 in (200, 202, 204) else 30
        # normal tick: an exec counts as use and keeps the run growing toward 480 min.
        st4, p4 = api("POST", "/v1/machines/%s/exec" % MID, {"cmd": "true", "timeoutSeconds": 20})
        print("exec -> %s %s" % (st4, p4.get("code") or ""))
        return 0 if st4 in (200, 202) else 30

    # not running
    if cool and left > 0:
        print("waiting max-run cooldown: %d s left" % left)
        return 20
    st5, p5 = api("POST", "/v1/machines/%s/resume" % MID, {}, idem="resume-%d" % now)
    print("resume from %s -> %s %s" % (state, st5, p5.get("code") or ""))
    if st5 in (200, 202, 204):
        return 0
    st6, p6 = api("POST", "/v1/machines/%s/exec" % MID, {"cmd": "true", "timeoutSeconds": 20})
    print("exec wake -> %s %s" % (st6, p6.get("code") or ""))
    return 0 if st6 in (200, 202) else 30


if __name__ == "__main__":
    sys.exit(main())
