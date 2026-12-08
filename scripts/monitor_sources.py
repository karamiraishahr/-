#!/usr/bin/env python3
"""Monitor curated official source pages and report technical changes.

This script does not determine legal validity and does not download or replace
regulations. It fingerprints normalized visible page text and records status.
"""
from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor
import hashlib
import html
import json
import os
import re
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "00-مدیریت" / "منابع-پایش.csv"
STATE_FILE = ROOT / "00-مدیریت" / "وضعیت-پایش.json"
MAX_BODY_BYTES = 5 * 1024 * 1024
TIMEOUT_SECONDS = 12
USER_AGENT = "BuildingRulesSourceMonitor/1.0 (+https://github.com/karamiraishahr/-)"


class VisibleTextParser(HTMLParser):
    """Extract visible text and link targets while ignoring script-like content."""

    IGNORED = {"script", "style", "noscript", "svg", "iframe", "template", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignored_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.IGNORED:
            self._ignored_depth += 1
            return
        if self._ignored_depth == 0 and tag == "a":
            href = dict(attrs).get("href")
            if href and not href.startswith(("javascript:", "data:", "#")):
                self.parts.append(" LINK " + href + " ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.IGNORED and self._ignored_depth:
            self._ignored_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._ignored_depth == 0 and data.strip():
            self.parts.append(data.strip())

    def text(self) -> str:
        value = html.unescape(" ".join(self.parts))
        return re.sub(r"\s+", " ", value).strip()


def normalize_body(body: bytes, content_type: str) -> str:
    charset_match = re.search(r"charset=([\w.-]+)", content_type, flags=re.I)
    charset = charset_match.group(1).strip('"') if charset_match else "utf-8"
    try:
        decoded = body.decode(charset, errors="replace")
    except LookupError:
        decoded = body.decode("utf-8", errors="replace")

    parser = VisibleTextParser()
    try:
        parser.feed(decoded)
        visible = parser.text()
    except Exception:
        visible = ""

    if not visible:
        # Fallback for minimal or imperfect HTML pages.
        visible = re.sub(r"<[^>]*>", " ", decoded)
        visible = html.unescape(visible)
        visible = re.sub(r"\s+", " ", visible).strip()

    return visible[:2_000_000]


def fetch_source(url: str) -> dict[str, object]:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return {"status": 0, "fingerprint": None, "final_url": url, "error": "نشانی نامعتبر"}

    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
        },
    )
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            status = int(response.status)
            final_url = response.geturl()
            content_type = response.headers.get("Content-Type", "")
            body = response.read(MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                return {
                    "status": status,
                    "fingerprint": None,
                    "final_url": final_url,
                    "error": "حجم پاسخ از حد مجاز پایش بیشتر است",
                }
            normalized = normalize_body(body, content_type)
            fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            return {
                "status": status,
                "fingerprint": fingerprint,
                "final_url": final_url,
                "error": None,
            }
    except HTTPError as exc:
        return {
            "status": int(exc.code),
            "fingerprint": None,
            "final_url": exc.geturl(),
            "error": f"HTTP {exc.code}",
        }
    except (TimeoutError, URLError, OSError) as exc:
        return {
            "status": 0,
            "fingerprint": None,
            "final_url": url,
            "error": f"{type(exc).__name__}: {exc}",
        }
    except Exception as exc:  # Keep one failing source from hiding the others.
        return {
            "status": 0,
            "fingerprint": None,
            "final_url": url,
            "error": f"{type(exc).__name__}: {exc}",
        }


def load_sources() -> list[dict[str, str]]:
    if not REGISTRY.exists():
        raise FileNotFoundError(f"فهرست پایش پیدا نشد: {REGISTRY}")
    with REGISTRY.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    enabled = [row for row in rows if row.get("فعال", "").strip() == "1"]
    if not enabled:
        raise ValueError("هیچ منبع فعالی در فهرست پایش تعریف نشده است.")
    for row in enabled:
        if not row.get("شناسه") or not row.get("نشانی"):
            raise ValueError("در فهرست پایش، شناسه و نشانی هر منبع الزامی است.")
    return enabled


def load_state() -> dict[str, object]:
    if not STATE_FILE.exists():
        return {"version": 1, "sources": {}}
    with STATE_FILE.open("r", encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict) or not isinstance(state.get("sources"), dict):
        raise ValueError("ساختار فایل وضعیت پایش معتبر نیست.")
    return state


def write_github_output(name: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def write_summary(changes: list[dict[str, object]], count: int) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    lines = [
        "# گزارش پایش منابع رسمی",
        "",
        f"تعداد منابع بررسی‌شده: **{count}**",
        f"تغییر یا وضعیت نیازمند بررسی: **{len(changes)}**",
        "",
    ]
    if changes:
        lines.extend(["| منبع | نوع تغییر | وضعیت | نشانی |", "|---|---|---:|---|"])
        for item in changes:
            lines.append(
                f"| {item['title']} | {item['change_type']} | {item['status']} | {item['url']} |"
            )
    else:
        lines.append("در این نوبت تغییری نسبت به وضعیت ثبت‌شده شناسایی نشد.")
    lines.extend(["", "این گزارش فقط تغییر فنی صفحه یا وضعیت دسترسی را نشان می‌دهد؛ اعتبار حقوقی سند را تأیید نمی‌کند."])
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main() -> int:
    sources = load_sources()
    old_state = load_state()
    old_sources = old_state["sources"]
    new_sources: dict[str, object] = {}
    changes: list[dict[str, object]] = []
    state_changed = False

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = {
            source["شناسه"].strip(): executor.submit(fetch_source, source["نشانی"].strip())
            for source in sources
        }
        current_results = {key: future.result() for key, future in futures.items()}

    for source in sources:
        source_id = source["شناسه"].strip()
        url = source["نشانی"].strip()
        current = current_results[source_id]
        previous = old_sources.get(source_id)
        new_record = {
            "title": source["عنوان"].strip(),
            "url": url,
            "status": current["status"],
            "fingerprint": current["fingerprint"],
            "final_url": current["final_url"],
            "error": current["error"],
        }
        new_sources[source_id] = new_record

        change_type = None
        if previous is None:
            state_changed = True
            if current["status"] != 200 or current["fingerprint"] is None:
                change_type = "first_check_unavailable"
        elif previous.get("status") != current["status"]:
            state_changed = True
            change_type = "status_changed"
        elif current["status"] == 200 and previous.get("fingerprint") != current["fingerprint"]:
            state_changed = True
            change_type = "page_content_changed"
        elif previous.get("final_url") != current["final_url"]:
            state_changed = True
            change_type = "redirect_changed"

        if change_type:
            changes.append({
                "id": source_id,
                "title": source["عنوان"].strip(),
                "category": source["حوزه"].strip(),
                "url": url,
                "final_url": current["final_url"],
                "change_type": change_type,
                "status": current["status"],
                "error": current["error"],
                "previous_fingerprint": previous.get("fingerprint") if previous else None,
                "current_fingerprint": current["fingerprint"],
            })

    if set(old_sources.keys()) != set(new_sources.keys()):
        state_changed = True

    new_state = {"version": 1, "sources": new_sources}
    should_write_state = state_changed or not STATE_FILE.exists()
    if should_write_state:
        STATE_FILE.write_text(
            json.dumps(new_state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    write_github_output("has_changes", "true" if changes else "false")
    write_github_output("state_changed", "true" if should_write_state else "false")
    write_github_output(
        "changes_json",
        json.dumps(changes, ensure_ascii=False, separators=(",", ":")),
    )
    write_summary(changes, len(sources))

    print(f"بررسی {len(sources)} منبع پایان یافت؛ {len(changes)} مورد نیازمند بررسی است.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"خطای پایش منابع: {exc}", file=sys.stderr)
        raise SystemExit(1)
