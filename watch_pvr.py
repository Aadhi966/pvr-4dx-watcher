import json
import os
import re
from pathlib import Path
import urllib.error
import urllib.request

STATE_FILE = Path("state.json")
CSESSIONS_URL = "https://api3.pvrcinemas.com/api/v1/booking/content/csessions"

# Pre-configured for PVR Superplex LuLu Mall Trivandrum
CINEMA_ID = os.environ.get("PVR_CINEMA_ID", "500")
CITY = os.environ.get("PVR_CITY", "Trivandrum")
MOVIE_KEYWORD = os.environ.get("MOVIE_KEYWORD", "doomsday").lower()
FORMAT_KEYWORD = os.environ.get("FORMAT_KEYWORD", "4dx").lower()
DATES = [d.strip() for d in os.environ.get("TARGET_DATES", "").split(",") if d.strip()]
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()

TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?:\s*[APap][Mm])?\b")


def post_csessions(payload: dict) -> tuple[int, dict | list | None, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Authorization": "Bearer ",
        "chain": "PVR",
        "city": CITY,
        "country": "INDIA",
        "appVersion": "1.0",
        "platform": "WEBSITE",
        "flow": "PVRINOX",
        "Origin": "https://www.pvrcinemas.com",
        "Referer": "https://www.pvrcinemas.com/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(CSESSIONS_URL, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw), raw
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        return exc.code, None, err_body


def extract_slots(data: dict | list, date_str: str) -> list[str]:
    slots: set[str] = set()

    def walk(node, movie_ctx: str = "", exp_ctx: str = "") -> None:
        if isinstance(node, list):
            for item in node:
                walk(item, movie_ctx, exp_ctx)
            return
        if not isinstance(node, dict):
            return

        cur_movie = movie_ctx
        cur_exp = exp_ctx

        # Check nested movie object (common in PVR responses: movieRe)
        movie_obj = node.get("movieRe") if isinstance(node.get("movieRe"), dict) else None
        for source in (movie_obj, node):
            if not isinstance(source, dict):
                continue
            for key in ("filmName", "movieName", "mName", "filmTitle", "title"):
                val = source.get(key)
                if isinstance(val, str) and val.strip():
                    cur_movie = val.strip()
                    break
            else:
                if isinstance(source.get("n"), str) and (
                    source is movie_obj or "shows" in node or "sessions" in node
                ):
                    cur_movie = source["n"].strip()

        for key in (
            "experience",
            "exp",
            "format",
            "filmFormat",
            "screenFormat",
            "displayExperience",
            "expKey",
        ):
            val = node.get(key)
            if isinstance(val, str) and val.strip():
                cur_exp = val.strip()
                break

        for key in ("showTime", "showTimeStr", "displayShowTime", "st", "time"):
            val = node.get(key)
            if isinstance(val, str) and TIME_RE.search(val):
                context_blob = f"{cur_movie} {cur_exp} {json.dumps(node)}".lower()
                if MOVIE_KEYWORD in context_blob and (
                    not FORMAT_KEYWORD or FORMAT_KEYWORD in context_blob
                ):
                    slots.add(f"{date_str} | {cur_exp or '4DX'} | {val.strip()}")

        for val in node.values():
            if isinstance(val, (dict, list)):
                walk(val, cur_movie, cur_exp)

    walk(data)
    return sorted(slots)


def fetch_day_sessions(date_str: str) -> tuple[str, list[str]]:
    payload_variants = [
        {"city": CITY, "cid": CINEMA_ID, "dated": date_str, "qr": "NO", "superStar": "NO"},
        {"cinemaId": CINEMA_ID, "date": date_str},
    ]

    last_status = 0
    last_raw = ""
    for payload in payload_variants:
        status, data, raw = post_csessions(payload)
        last_status, last_raw = status, raw
        if status == 200 and data is not None:
            output = data.get("output") if isinstance(data, dict) else data
            if output:
                slots = extract_slots(data, date_str)
                if slots:
                    print(f"[{date_str}] OPEN ({len(slots)} slots): {slots}")
                    return "OPEN", slots
                if MOVIE_KEYWORD in raw.lower():
                    print(
                        f"[{date_str}] DEBUG: '{MOVIE_KEYWORD}' found in response, "
                        f"but 0 '{FORMAT_KEYWORD}' slots parsed. Snippet: {raw[:400]}"
                    )
                else:
                    print(f"[{date_str}] 200 OK - no '{MOVIE_KEYWORD}' listed yet.")
                return "NO_MATCH", []

    if last_status in (400, 404, 500, 200):
        print(f"[{date_str}] CLOSED (HTTP {last_status}): {last_raw[:200]}")
        return "CLOSED", []

    raise RuntimeError(f"Unexpected HTTP {last_status} for {date_str}: {last_raw[:200]}")


def notify(title: str, message: str) -> None:
    if not NTFY_TOPIC:
        print(f"[NOTIFY SKIPPED - NTFY_TOPIC empty] {title}\n{message}")
        return
    req = urllib.request.Request(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": title, "Priority": "high", "Tags": "movie_camera"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15):
        print(f"Notification sent to ntfy topic '{NTFY_TOPIC}'.")


def main() -> None:
    if not DATES:
        raise SystemExit("No TARGET_DATES configured.")

    previous = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    current = {}

    for d in DATES:
        status, slots = fetch_day_sessions(d)
        current[d] = {"status": status, "slots": slots}

    if previous and current != previous:
        lines = []
        for d, info in current.items():
            prev_info = previous.get(d, {})
            if info != prev_info:
                old_status = prev_info.get("status", "NEW")
                lines.append(
                    f"{d}: {old_status} -> {info['status']} ({len(info['slots'])} 4DX slots)"
                )
                for s in info["slots"]:
                    if s not in prev_info.get("slots", []):
                        lines.append(f"  + {s}")
        if lines:
            notify("PVR LuLu 4DX Update", "\n".join(lines))
    elif not previous:
        print("Baseline recorded; no alert sent on first run.")
    else:
        print("No changes detected.")

    STATE_FILE.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
