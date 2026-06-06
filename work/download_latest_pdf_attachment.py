import argparse
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

import requests


DEFAULT_BASE_URL = "http://localhost:8082/energy-cost"


def fetch_busi_id_from_db(mysql_url, mysql_user, mysql_password, sql, params):
    try:
        import pymysql
    except ImportError as exc:
        raise RuntimeError("pymysql is required when using database mode") from exc

    parsed = urllib.parse.urlparse(mysql_url)
    query = urllib.parse.parse_qs(parsed.query)
    database = parsed.path.lstrip("/")
    charset = query.get("charset", ["utf8mb4"])[0]

    conn = pymysql.connect(
        host=parsed.hostname or "localhost",
        port=parsed.port or 3306,
        user=mysql_user,
        password=mysql_password,
        database=database,
        charset=charset,
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            row = cursor.fetchone()
    finally:
        conn.close()

    if not row:
        raise RuntimeError("database query returned no rows")

    if "busi_id" in row:
        return row["busi_id"]
    if "busiId" in row:
        return row["busiId"]
    if len(row) == 1:
        return next(iter(row.values()))
    raise RuntimeError("database query must return busi_id, busiId, or exactly one column")


def normalize_attachments(payload):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        raise RuntimeError("attachment list response is not JSON object or array")

    for key in ("data", "rows", "records", "list"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            nested = normalize_attachments(value)
            if nested:
                return nested
    return []


def parse_created_at(item):
    value = item.get("createtime") or item.get("createTime") or item.get("createdAt")
    if value is None:
        return ""
    return str(value)


def pick_latest_pdf_attachment(attachments):
    pdf_items = [
        item
        for item in attachments
        if "pdf" in str(item.get("filename") or item.get("fileName") or "").lower()
    ]
    if not pdf_items:
        raise RuntimeError("no PDF attachment found in attachment list response")

    return max(pdf_items, key=parse_created_at)


def build_attachment_urls(base_url, busi_id, attachment):
    base_url = base_url.rstrip("/")
    list_url = f"{base_url}/common/attachments/list?busiId={urllib.parse.quote(str(busi_id))}"

    attachment_id = attachment.get("id")
    shard_key = attachment.get("shardKey") or attachment.get("shardkey")
    if attachment_id is None or not shard_key:
        raise RuntimeError("selected attachment must contain id and shardKey/shardkey")

    query = urllib.parse.urlencode(
        {
            "id": str(attachment_id),
            "shardKey": str(shard_key),
            "thumbnail": "",
        }
    )
    download_url = f"{base_url}/common/attachments/download?{query}"
    return list_url, download_url


def fetch_latest_pdf_download_url(base_url, busi_id, session):
    list_url = f"{base_url.rstrip('/')}/common/attachments/list?busiId={urllib.parse.quote(str(busi_id))}"
    response = session.get(list_url, timeout=30)
    response.raise_for_status()
    payload = response.json()
    attachment = pick_latest_pdf_attachment(normalize_attachments(payload))
    _, download_url = build_attachment_urls(base_url, busi_id, attachment)
    return attachment, download_url


def wait_for_download(download_dir, before, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        current = {p for p in download_dir.iterdir() if p.is_file()}
        completed = [
            p
            for p in current - before
            if not p.name.endswith(".crdownload") and not p.name.endswith(".tmp")
        ]
        if completed:
            return max(completed, key=lambda p: p.stat().st_mtime)
        time.sleep(0.5)
    raise TimeoutError(f"download did not finish within {timeout} seconds")


def download_via_cdp(download_url, download_dir, cdp_url, timeout):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("playwright is required for CDP download mode") from exc

    download_dir.mkdir(parents=True, exist_ok=True)
    before = {p for p in download_dir.iterdir() if p.is_file()}

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(cdp_url)
        try:
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
            client = context.new_cdp_session(page)
            client.send(
                "Page.setDownloadBehavior",
                {"behavior": "allow", "downloadPath": str(download_dir.resolve())},
            )
            page.goto(download_url, wait_until="domcontentloaded", timeout=timeout * 1000)
            return wait_for_download(download_dir, before, timeout)
        finally:
            browser.close()


def write_metadata(download_dir, busi_id, attachment, download_url, file_path):
    metadata = {
        "busiId": str(busi_id),
        "attachment": attachment,
        "downloadUrl": download_url,
        "downloadedFile": str(file_path),
    }
    metadata_path = download_dir / "latest_pdf_attachment.json"
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    return metadata_path


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Fetch latest PDF attachment by busi_id and download it through Chrome CDP."
    )
    parser.add_argument("--base-url", default=os.getenv("ENERGY_COST_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--busi-id", help="Known busi_id. If omitted, database options are required.")
    parser.add_argument("--download-dir", default="downloads")
    parser.add_argument("--cdp-url", default=os.getenv("CDP_URL", "http://127.0.0.1:9222"))
    parser.add_argument("--timeout", type=int, default=60)

    parser.add_argument("--mysql-url", default=os.getenv("MYSQL_URL"))
    parser.add_argument("--mysql-user", default=os.getenv("MYSQL_USER"))
    parser.add_argument("--mysql-password", default=os.getenv("MYSQL_PASSWORD"))
    parser.add_argument("--sql", help="SQL that returns busi_id, busiId, or a single busi_id column.")
    parser.add_argument("--param", action="append", default=[], help="SQL parameter. Can be repeated.")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv or sys.argv[1:])
    session = requests.Session()

    busi_id = args.busi_id
    if not busi_id:
        missing = [
            name
            for name, value in (
                ("--mysql-url", args.mysql_url),
                ("--mysql-user", args.mysql_user),
                ("--mysql-password", args.mysql_password),
                ("--sql", args.sql),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(f"missing database options: {', '.join(missing)}")
        busi_id = fetch_busi_id_from_db(
            args.mysql_url,
            args.mysql_user,
            args.mysql_password,
            args.sql,
            tuple(args.param),
        )

    attachment, download_url = fetch_latest_pdf_download_url(args.base_url, busi_id, session)
    download_dir = Path(args.download_dir)
    file_path = download_via_cdp(download_url, download_dir, args.cdp_url, args.timeout)
    metadata_path = write_metadata(download_dir, busi_id, attachment, download_url, file_path)

    print(f"busi_id: {busi_id}")
    print(f"attachment_id: {attachment.get('id')}")
    print(f"filename: {attachment.get('filename') or attachment.get('fileName')}")
    print(f"createtime: {parse_created_at(attachment)}")
    print(f"download_url: {download_url}")
    print(f"downloaded_file: {file_path}")
    print(f"metadata: {metadata_path}")


if __name__ == "__main__":
    main()
