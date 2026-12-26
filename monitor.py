#!/usr/bin/env python3
"""AtomGit openEuler opensource-intern claimable task monitor."""

import argparse
import datetime
import json
import os
import re
import smtplib
import sys
import urllib.error
import urllib.request
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")

API_BASE = "https://atomgit.com/api/v5/repos/openeuler/opensource-intern"
BLOCKED_LABELS = {
    "intern-task-assigned",
    "intern-task-rewiew",
    "intern-task-review",
    "intern-task-assign",
}
EXCLUDED_NUMBERS = {"120", "136"}
EXCLUDED_TITLE_KEYWORDS = ("测试任务说明", "安装指导手册")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def fetch_json(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "atomgit-intern-monitor/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_iso_dt(value):
    if not value:
        return None
    v = value.replace("Z", "+00:00")
    try:
        return datetime.datetime.fromisoformat(v)
    except ValueError:
        return None


def fetch_open_issues():
    issues = []
    page = 1
    while True:
        url = f"{API_BASE}/issues?state=open&per_page=100&page={page}"
        batch = fetch_json(url)
        if not batch:
            break
        issues.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return issues


def has_recent_unreleased_claim(issue_number, now_utc):
    """Double-check issue comments to avoid false positives when bot hasn't labeled yet."""
    try:
        comments = fetch_json(f"{API_BASE}/issues/{issue_number}/comments?per_page=100")
    except Exception:
        return False

    last_claim_time = None
    last_release_time = None
    for c in comments:
        body = (c.get("body") or "").strip()
        ts = parse_iso_dt(c.get("created_at"))
        if not ts:
            continue
        if "/intern-assign" in body:
            last_claim_time = ts
        if any(k in body for k in ("任务已被释放", "/intern-unassign", "取消认领")):
            last_release_time = ts

    if last_claim_time and (not last_release_time or last_claim_time > last_release_time):
        if (now_utc - last_claim_time).days <= 7:
            return True
    return False


def classify_issue(issue):
    labels = {lb.get("name", "") for lb in issue.get("labels", [])}
    title = issue.get("title", "")
    text = f"{title} {' '.join(labels)}".lower()

    if "intern-ai" in text or any(
        k in text for k in ("agent", "llm", "grader", "大模型", "智能诊断", "ai", "openclaw", "cursor")
    ):
        return "AI / Agent / LLM"
    if "bigdata" in text or any(k in text for k in ("bigtop", "kudu", "impala", "redis", "大数据")):
        return "大数据"
    if "embedded" in text or any(k in text for k in ("嵌入式", "内核", "kernel", "arm", "驱动")):
        return "嵌入式 / 内核"
    if "intern-infra" in text or any(k in text for k in ("signatrust", "ci", "infra", "基础设施", "安全")):
        return "基础设施 / 安全"
    if "sig-oscourse" in text or "intern-oscourse" in text or "轻舟" in title:
        return "OSCourse / 系统与工具"
    return "其他方向"


def extract_score(body):
    if not body:
        return "未知"
    m = re.search(r"【任务分值】\s*([^\n\r]+)", body)
    return m.group(1).strip() if m else "未知"


def is_legacy_expired(body, now_utc):
    if not body:
        return False
    m = re.search(r"(202[0-9])[-/年](\d{1,2})[-/月](\d{1,2})", body)
    if m:
        year = int(m.group(1))
        if year < now_utc.year - 1:
            return True
    return False


def find_claimable_issues(recent_days=90):
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff = now_utc - datetime.timedelta(days=recent_days)
    issues = fetch_open_issues()
    claimable = []

    for issue in issues:
        num = str(issue.get("number", ""))
        title = issue.get("title", "")
        body = issue.get("body") or ""
        labels = [lb.get("name", "") for lb in issue.get("labels", [])]
        label_set = set(labels)

        if num in EXCLUDED_NUMBERS:
            continue
        if any(k in title for k in EXCLUDED_TITLE_KEYWORDS):
            continue
        if label_set & BLOCKED_LABELS:
            continue

        created_at = parse_iso_dt(issue.get("created_at"))
        updated_at = parse_iso_dt(issue.get("updated_at"))
        latest_ts = max(filter(None, [created_at, updated_at]), default=None)
        if not latest_ts or latest_ts < cutoff:
            continue
        if created_at and created_at.year < now_utc.year - 1 and is_legacy_expired(body, now_utc):
            continue

        if has_recent_unreleased_claim(num, now_utc):
            continue

        claimable.append(
            {
                "number": num,
                "title": title,
                "url": issue.get("html_url", f"https://atomgit.com/openeuler/opensource-intern/issues/{num}"),
                "category": classify_issue(issue),
                "score": extract_score(body),
                "labels": labels,
                "created_at": (issue.get("created_at") or "")[:10],
                "updated_at": (issue.get("updated_at") or "")[:10],
            }
        )

    return claimable


def build_email_content(tasks):
    grouped = {}
    for t in tasks:
        grouped.setdefault(t["category"], []).append(t)

    lines = [f"检测到 {len(tasks)} 个近期可认领的 openEuler 开源实习任务：\n"]
    html_parts = [
        f"<h3>检测到 {len(tasks)} 个近期可认领的 openEuler 开源实习任务</h3>"
    ]

    for category, items in grouped.items():
        lines.append(f"【{category}】（{len(items)} 项）")
        html_parts.append(f"<h4>【{category}】（{len(items)} 项）</h4><ul>")
        for it in items:
            lines.append(
                f"  - #{it['number']} {it['title']} | 分值: {it['score']} | 创建: {it['created_at']}\n"
                f"    链接: {it['url']}"
            )
            html_parts.append(
                f"<li><a href=\"{it['url']}\">#{it['number']} {it['title']}</a> "
                f"（分值：{it['score']}｜创建：{it['created_at']}）</li>"
            )
        lines.append("")
        html_parts.append("</ul>")

    return "\n".join(lines), "".join(html_parts)


def send_email(cfg, subject, text_body, html_body):
    smtp_host = cfg["smtp_host"]
    smtp_port = int(cfg.get("smtp_port", 465))
    sender = cfg["sender_email"]
    password = cfg["smtp_password"]
    receiver = cfg.get("receiver_email") or sender

    if not password or "授权码" in password:
        raise RuntimeError(f"尚未在 {CONFIG_PATH} 中填写有效的 QQ 邮箱 SMTP 授权码")

    msg = MIMEMultipart("alternative")
    msg["From"] = sender
    msg["To"] = receiver
    msg["Subject"] = Header(subject, "utf-8")
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
        server.login(sender, password)
        server.sendmail(sender, [receiver], msg.as_string())


def load_config():
    cfg = load_json(CONFIG_PATH, {})
    return {
        "smtp_host": os.environ.get("SMTP_HOST") or cfg.get("smtp_host", "smtp.qq.com"),
        "smtp_port": int(os.environ.get("SMTP_PORT") or cfg.get("smtp_port", 465)),
        "sender_email": os.environ.get("SENDER_EMAIL") or cfg.get("sender_email", ""),
        "receiver_email": os.environ.get("RECEIVER_EMAIL") or cfg.get("receiver_email", ""),
        "smtp_password": os.environ.get("SMTP_PASSWORD") or cfg.get("smtp_password", ""),
        "recent_days": int(os.environ.get("RECENT_DAYS") or cfg.get("recent_days", 90)),
    }


def main():
    parser = argparse.ArgumentParser(description="Monitor AtomGit openEuler intern issues.")
    parser.add_argument("--dry-run", action="store_true", help="Print results without sending email or updating state.")
    parser.add_argument("--test-email", action="store_true", help="Send a test email to verify SMTP configuration.")
    args = parser.parse_args()

    cfg = load_config()
    recent_days = int(cfg.get("recent_days", 90))

    if args.test_email:
        send_email(
            cfg,
            "[测试] AtomGit openEuler 开源实习任务监控已就绪",
            "这是一封测试邮件，说明你的 QQ 邮箱 SMTP 配置正常。",
            "<p>这是一封测试邮件，说明你的 QQ 邮箱 SMTP 配置正常。</p>",
        )
        print("TEST_EMAIL_SENT")
        return

    claimable = find_claimable_issues(recent_days=recent_days)
    state = load_json(STATE_PATH, {"notified_numbers": []})
    notified = set(state.get("notified_numbers", []))

    current_numbers = {t["number"] for t in claimable}
    new_tasks = [t for t in claimable if t["number"] not in notified]

    if not claimable:
        print("NO_CLAIMABLE_TASKS")
        if not args.dry_run:
            # Reset notified list for issues that are no longer claimable
            save_json(STATE_PATH, {"notified_numbers": sorted(notified & current_numbers)})
        return

    text_body, html_body = build_email_content(new_tasks if new_tasks else claimable)
    if args.dry_run:
        print(text_body)
        return

    if not new_tasks:
        print(f"ALREADY_NOTIFIED: {sorted(current_numbers)}")
        return

    subject = f"[可认领] openEuler 开源实习新增 {len(new_tasks)} 个任务"
    send_email(cfg, subject, text_body, html_body)
    save_json(STATE_PATH, {"notified_numbers": sorted(current_numbers)})
    print(f"NOTIFIED {len(new_tasks)} TASKS: {[t['number'] for t in new_tasks]}")


if __name__ == "__main__":
    main()
