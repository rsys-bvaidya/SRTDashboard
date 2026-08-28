"""
SIT Execution Dashboard — Flask backend
----------------------------------------
Polls remote servers via SSH/SFTP and returns execution status:
  - If Agent-Log-Aggregated.html exists  → suite COMPLETED, parse HTML for pass/fail
  - Otherwise                            → suite RUNNING, aggregate *.xml files
"""

import os
import json
import re
import ssl
import smtplib
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from html import escape as html_escape
from threading import Lock
from time import monotonic
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUNTIME_AGG_LOG_PATH = os.path.join(BASE_DIR, 'runtime_xml_aggregation.log')
ISSUE_KEY_RE = re.compile(r'\b([A-Z][A-Z0-9]+-\d+)\b')
MSIT_ID_RE = re.compile(r'\bMSIT-\d+\b', re.IGNORECASE)

JIRA_BASE_URL = os.getenv('JIRA_BASE_URL', 'https://alm.radisys.com/jira').rstrip('/')
JIRA_PROJECT_KEY = os.getenv('JIRA_PROJECT_KEY', 'MSIT').upper()
JIRA_TEST_PLAN_ID = os.getenv('JIRA_TEST_PLAN_ID', 'MSIT-2275').upper()
JIRA_TESTCASE_FIELD_NAME = os.getenv('JIRA_TESTCASE_FIELD_NAME', 'TestCase ID')
JIRA_TESTCASE_FIELD_FALLBACK = os.getenv('JIRA_TESTCASE_FIELD_FALLBACK', 'customfield_10310')
### PASTE line 40-52 HERE -->BHARTI --> Removed tokens from commit

BUG_CACHE_TTL_SECONDS = max(30, int(os.getenv('BUG_CACHE_TTL_SECONDS', '300')))
BUG_CACHE_LOCK = Lock()
BUG_CACHE = {
    'expires_at': 0.0,
    'plan_key': None,
    'cycle_id': None,
    '_cycle_defects_payload': [],
    'defect_map': {},
    'error': None,
}
FIELD_CACHE = {}

MODE_RUNTIME = 'runtime'
MODE_JENKINS = 'jenkins'

SIT_SUMMARY_PLANS = [
    {'key': 'MSIT-2579', 'name': 'TN Daily Executions'},
    {'key': 'MSIT-2580', 'name': 'NTN Daily Executions'},
    {'key': 'MSIT-2566', 'name': 'NXP NTN PAL AMAZON'},
    {'key': 'MSIT-2570', 'name': 'NXP NTN OTA AMAZON'},
]

SMTP_HOST = os.getenv('SMTP_HOST', 'mail.radisys.com')
SMTP_PORT = int(os.getenv('SMTP_PORT', '25'))
EMAIL_FROM_ADDR = os.getenv('EMAIL_FROM_ADDR', 'donotreply@radisys.com')
EMAIL_RECIPIENTS_ENV = os.getenv('EMAIL_RECIPIENTS', '')
DEFAULT_EMAIL_RECIPIENTS = [
    'Bharti.Vaidya@radisys.com',
    'Nagender.Verma@radisys.com',
    'Aadesh@radisys.com',
    'Ritesh.Kumar@radisys.com',
    'Rahul.Ranjan@radisys.com',
    'Subramani.Govindaraj@radisys.com',
    'Indu.Bala@radisys.com',
    'Arpit.Mishra@radisys.com',
    'Sindhu.Jain@radisys.com',
]


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def load_config():
    config_path = os.path.join(BASE_DIR, 'config.json')
    with open(config_path, encoding='utf-8') as fh:
        return json.load(fh)


def normalize_dashboard_mode(mode_raw):
    mode = str(mode_raw or '').strip().lower()
    if mode in {'jenkins', 'last_jenkins', 'lastjenkins', 'last-jenkins'}:
        return MODE_JENKINS
    return MODE_RUNTIME


def select_logs_path(server, mode):
    mode = normalize_dashboard_mode(mode)
    if mode == MODE_JENKINS:
        return (
            server.get('Jenkins_logs_path')
            or server.get('jenkins_logs_path')
            or server.get('logs_path')
        )
    return server.get('logs_path') or server.get('Jenkins_logs_path')


def dashboard_email_recipients():
    if EMAIL_RECIPIENTS_ENV.strip():
        return [addr.strip() for addr in EMAIL_RECIPIENTS_ENV.split(',') if addr.strip()]
    return list(DEFAULT_EMAIL_RECIPIENTS)


def now_ist(offset_fmt='%d %b %Y %I:%M %p IST'):
    utc_now = datetime.utcnow().replace(microsecond=0)
    return (utc_now + timedelta(hours=5, minutes=30)).strftime(offset_fmt)


def mode_label(mode):
    return 'Last Jenkins Run' if normalize_dashboard_mode(mode) == MODE_JENKINS else 'Run-time Dashboard'


def build_dashboard_attachment_html(servers, view_mode):
    rows = []
    total_pass = total_fail = total_exec = total_planned = 0

    for server in servers:
        planned = int(server.get('planned') or 0)
        passed = int(server.get('passed') or 0)
        failed = int(server.get('failed') or 0)
        executed = int(server.get('total') or 0)
        pct = float(server.get('pass_percent') or 0.0)
        total_planned += planned
        total_pass += passed
        total_fail += failed
        total_exec += executed

        status = server.get('status', 'ok')
        state = str(server.get('execution_state', 'unknown')).lower()
        if status == 'error':
            state_label = 'ERROR'
            row_bg = '#ffebee'
        elif state == 'completed':
            state_label = 'COMPLETED'
            row_bg = '#e8f5e9' if failed == 0 else '#ffebee'
        elif state == 'running':
            state_label = 'RUNNING'
            row_bg = '#e3f2fd'
        elif state == 'not_started':
            state_label = 'NOT STARTED'
            row_bg = '#fff8e1'
        else:
            state_label = 'UNKNOWN'
            row_bg = '#f5f5f5'

        rows.append(
            '<tr style="background:{}">'.format(row_bg)
            + '<td style="padding:8px;border:1px solid #cfd8dc;font-weight:600">{}</td>'.format(
                html_escape(str(server.get('name') or ''))
            )
            + '<td style="padding:8px;border:1px solid #cfd8dc">{}</td>'.format(
                html_escape(str(server.get('host') or ''))
            )
            + '<td style="padding:8px;border:1px solid #cfd8dc">{}</td>'.format(
                html_escape(str(server.get('execution_date') or '-'))
            )
            + '<td style="padding:8px;border:1px solid #cfd8dc">{}</td>'.format(state_label)
            + '<td style="padding:8px;border:1px solid #cfd8dc;text-align:right">{}</td>'.format(
                planned if planned > 0 else '-'
            )
            + '<td style="padding:8px;border:1px solid #cfd8dc;text-align:right">{}</td>'.format(
                executed if executed > 0 else '-'
            )
            + '<td style="padding:8px;border:1px solid #cfd8dc;text-align:right;color:#1b5e20;font-weight:700">{}</td>'.format(
                passed if executed > 0 else '-'
            )
            + '<td style="padding:8px;border:1px solid #cfd8dc;text-align:right;color:#b71c1c;font-weight:700">{}</td>'.format(
                failed if executed > 0 else '-'
            )
            + '<td style="padding:8px;border:1px solid #cfd8dc;text-align:right">{}</td>'.format(
                ('{:.1f}%'.format(pct) if executed > 0 else '-')
            )
            + '<td style="padding:8px;border:1px solid #cfd8dc">{}</td>'.format(
                html_escape(str(server.get('error') or '-'))
            )
            + '</tr>'
        )

    overall_pct = (total_pass / total_exec * 100.0) if total_exec > 0 else 0.0
    table_rows = ''.join(rows) if rows else (
        '<tr><td colspan="10" style="padding:10px;border:1px solid #cfd8dc;text-align:center">No suites available.</td></tr>'
    )

    return (
        '<!DOCTYPE html><html><head><meta charset="UTF-8"><title>SIT Dashboard Report</title></head>'
        '<body style="font-family:Segoe UI,Arial,sans-serif;background:#eceff1;margin:0;padding:20px;color:#212121">'
        '<div style="max-width:1500px;margin:0 auto;background:#fff;border-radius:8px;overflow:hidden;box-shadow:0 1px 6px rgba(0,0,0,.15)">'
        '<div style="background:#0d47a1;color:#fff;padding:14px 18px">'
        '<div style="font-size:22px;font-weight:700">SIT Execution Dashboard Snapshot</div>'
        '<div style="font-size:13px;opacity:.9;margin-top:4px">View: <b>{}</b> | Captured: <b>{}</b></div>'
        '</div>'
        '<div style="padding:12px 18px;background:#f8f9fa;border-bottom:1px solid #cfd8dc">'
        '<table style="border-collapse:collapse;width:100%;font-size:13px"><tbody><tr>'
        '<td><b>Test Suites</b>: {}</td>'
        '<td><b>Total Attempted</b>: {}</td>'
        '<td><b>Total Executed</b>: {}</td>'
        '<td><b>Pass</b>: <span style="color:#1b5e20">{}</span></td>'
        '<td><b>Fail</b>: <span style="color:#b71c1c">{}</span></td>'
        '<td><b>Pass %</b>: {:.1f}%</td>'
        '</tr></tbody></table>'
        '</div>'
        '<div style="padding:16px">'
        '<table style="border-collapse:collapse;width:100%;font-size:13px">'
        '<thead><tr style="background:#455a64;color:#fff">'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:left">Test Suite</th>'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:left">Host</th>'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:left">Date</th>'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:left">Status</th>'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:right">Attempted</th>'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:right">Executed</th>'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:right">Pass</th>'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:right">Fail</th>'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:right">Pass %</th>'
        '<th style="padding:9px;border:1px solid #607d8b;text-align:left">Notes</th>'
        '</tr></thead><tbody>{}</tbody></table></div></div></body></html>'
    ).format(
        html_escape(mode_label(view_mode)),
        html_escape(now_ist()),
        len(servers),
        total_planned if total_planned > 0 else '-',
        total_exec if total_exec > 0 else '-',
        total_pass if total_exec > 0 else '-',
        total_fail if total_exec > 0 else '-',
        overall_pct,
        table_rows,
    )


def take_dashboard_snapshot_png(view_mode):
    """Capture the current dashboard page as PNG bytes using Playwright."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError('playwright is not installed') from exc

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 1600, 'height': 900})
        last_exc = None
        try:
            for attempt in range(1, 4):
                try:
                    cache_buster = int(datetime.utcnow().timestamp() * 1000)
                    target_url = f'http://localhost:5000/?mode={urllib_parse.quote(normalize_dashboard_mode(view_mode))}&snapshot_ts={cache_buster}'
                    with page.expect_response(lambda r: '/api/status' in r.url and r.status == 200, timeout=45000):
                        page.goto(target_url, wait_until='domcontentloaded', timeout=45000)
                    page.wait_for_timeout(2500)
                    return page.screenshot(full_page=True)
                except Exception as exc:
                    last_exc = exc
                    page.wait_for_timeout(1500)
            raise RuntimeError(f'Unable to capture live dashboard snapshot after retries: {last_exc}')
        finally:
            browser.close()


def send_dashboard_email_with_attachments(servers, view_mode):
    recipients = dashboard_email_recipients()
    if not recipients:
        raise RuntimeError('No email recipients configured')

    png_snapshot = take_dashboard_snapshot_png(view_mode)

    file_stamp = now_ist('%Y%m%d_%H%M_IST')
    png_name = f'sit_dashboard_{normalize_dashboard_mode(view_mode)}_{file_stamp}.png'
    subject = f'SIT Dashboard Snapshot ({mode_label(view_mode)}) - {now_ist()}'

    body_text = (
        'Hello Team,\n\n'
        f'Please find attached the latest {mode_label(view_mode)} dashboard snapshot (.png).\n\n'
        'Regards,\nSIT Execution Dashboard\n'
    )
    body_html = (
        '<html><body>'
        '<p>Hello Team,</p>'
        f'<p>Please find attached the latest <b>{html_escape(mode_label(view_mode))}</b> dashboard snapshot (.png).</p>'
        '<p>Regards,<br>SIT Execution Dashboard</p>'
        '</body></html>'
    )

    sent_recipients = []
    failed_recipients = []
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=45) as smtp:
        for recipient in recipients:
            try:
                msg = MIMEMultipart('mixed')
                msg['Subject'] = subject
                msg['From'] = EMAIL_FROM_ADDR
                msg['To'] = recipient
                msg['Date'] = formatdate(localtime=True)
                msg['Message-ID'] = make_msgid(domain='radisys.com')

                alt = MIMEMultipart('alternative')
                alt.attach(MIMEText(body_text, 'plain', 'utf-8'))
                alt.attach(MIMEText(body_html, 'html', 'utf-8'))
                msg.attach(alt)

                png_part = MIMEApplication(png_snapshot, _subtype='png')
                png_part.add_header('Content-Disposition', 'attachment', filename=png_name)
                msg.attach(png_part)

                refused = smtp.sendmail(EMAIL_FROM_ADDR, [recipient], msg.as_string())
                if refused:
                    failed_recipients.append({'recipient': recipient, 'reason': str(refused)})
                else:
                    sent_recipients.append(recipient)
            except Exception as exc:
                failed_recipients.append({'recipient': recipient, 'reason': str(exc)})

    return {
        'recipient_count': len(recipients),
        'sent_count': len(sent_recipients),
        'failed_count': len(failed_recipients),
        'failed_recipients': failed_recipients,
        'snapshot_attachment_name': png_name,
        'mode': normalize_dashboard_mode(view_mode),
    }


def jira_headers():
    headers = {'Accept': 'application/json'}
    if JIRA_BEARER_TOKEN:
        headers['Authorization'] = f'Bearer {JIRA_BEARER_TOKEN}'
    if JIRA_SRT_TOKEN:
        headers['synapsert-token'] = JIRA_SRT_TOKEN
    if JIRA_USERNAME:
        headers['X-AUSERNAME'] = JIRA_USERNAME
    return headers


def fetch_json(url):
    req = urllib_request.Request(url, headers=jira_headers())
    ssl_context = None
    if not JIRA_VERIFY_SSL:
        ssl_context = ssl._create_unverified_context()
    with urllib_request.urlopen(req, timeout=JIRA_TIMEOUT_SECONDS, context=ssl_context) as resp:
        payload = resp.read().decode('utf-8', errors='replace')
    return json.loads(payload)


def get_field_id_by_name(field_name):
    cached = FIELD_CACHE.get(field_name)
    if cached:
        return cached

    fields_meta = fetch_json(f'{JIRA_BASE_URL}/rest/api/2/field')
    for field in fields_meta:
        if not isinstance(field, dict):
            continue
        if str(field.get('name', '')).strip().lower() == field_name.lower():
            field_id = field.get('id')
            if field_id:
                FIELD_CACHE[field_name] = field_id
                return field_id
    return None


def get_testcase_field_id():
    return get_field_id_by_name(JIRA_TESTCASE_FIELD_NAME) or JIRA_TESTCASE_FIELD_FALLBACK


# ---------------------------------------------------------------------------
# SSH / SFTP helpers
# ---------------------------------------------------------------------------

def ssh_connect(server):
    try:
        import paramiko
    except ImportError:
        raise RuntimeError(
            'paramiko is not installed. Run:  pip install paramiko'
        )

    client = paramiko.SSHClient()
    # AutoAddPolicy is acceptable in a trusted lab/intranet environment.
    # Replace with RejectPolicy + known_hosts for stricter security.
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        hostname=server['host'],
        port=server.get('port', 22),
        username=server['username'],
        password=server['password'],
        timeout=15,
        banner_timeout=15,
        auth_timeout=15,
        allow_agent=False,       # don't try SSH agent
        look_for_keys=False,     # don't try key files — password only
    )
    return client


def remote_file_exists(sftp, path):
    try:
        sftp.stat(path)
        return True
    except (IOError, OSError):
        return False


def remote_file_date(sftp, path):
    """Return remote file modification date as DD-MMM-YY, or None."""
    try:
        st = sftp.stat(path)
        ts = getattr(st, 'st_mtime', None)
        if ts is None:
            return None
        return datetime.fromtimestamp(ts).strftime('%d-%b-%y')
    except (IOError, OSError, OverflowError, ValueError):
        return None


def latest_remote_file_date(sftp, base_dir, filenames):
    """Return latest remote file modification date from a list of filenames."""
    latest_ts = None
    for fname in filenames:
        try:
            st = sftp.stat(f'{base_dir}/{fname}')
            ts = getattr(st, 'st_mtime', None)
            if ts is None:
                continue
            if latest_ts is None or ts > latest_ts:
                latest_ts = ts
        except (IOError, OSError):
            continue

    if latest_ts is None:
        return None
    try:
        return datetime.fromtimestamp(latest_ts).strftime('%d-%b-%y')
    except (OverflowError, ValueError):
        return None


def append_runtime_agg_log(lines):
    """Append runtime XML aggregation debug lines; never break dashboard flow."""
    if not lines:
        return
    try:
        with open(RUNTIME_AGG_LOG_PATH, 'a', encoding='utf-8') as fh:
            for line in lines:
                fh.write(f'{line}\n')
    except Exception:
        # Logging must not impact status API behavior.
        pass


def read_runtime_agg_log_tail(max_lines=300):
    try:
        with open(RUNTIME_AGG_LOG_PATH, encoding='utf-8') as fh:
            lines = fh.read().splitlines()
        return '\n'.join(lines[-max_lines:])
    except FileNotFoundError:
        return '(runtime aggregation log file not created yet)'
    except Exception as exc:
        return f'(failed to read runtime aggregation log: {exc})'


# ---------------------------------------------------------------------------
# HTML report parser  (handles multiple Robot Framework versions + generics)
# ---------------------------------------------------------------------------

def parse_html_for_stats(html_content):
    """
    Try multiple strategies to extract (passed, failed) from an HTML report.
    Returns (int, int) or (None, None) when nothing is found.
    """

    # --- Strategy 1: RF 4+ JavaScript-embedded stats ---
    # window.output["stats"] = [[{"label":"All Tests","pass":N,"fail":M,...}],...]
    m = re.search(
        r'window\.output\s*\[\s*["\']stats["\']\s*\]\s*=\s*\[\s*\[({[^}]+})',
        html_content, re.DOTALL
    )
    if m:
        stat_obj = m.group(1)
        p = re.search(r'"pass"\s*:\s*(\d+)', stat_obj)
        f = re.search(r'"fail"\s*:\s*(\d+)', stat_obj)
        if p and f:
            return int(p.group(1)), int(f.group(1))

    # --- BeautifulSoup-based strategies ---
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_content, 'html.parser')

        # Strategy 2: RF3 table  <td class="col-stat-pass"> / <td class="col-stat-fail">
        pass_td = soup.find('td', class_='col-stat-pass')
        fail_td = soup.find('td', class_='col-stat-fail')
        if pass_td and fail_td:
            try:
                return (
                    int(re.sub(r'\D', '', pass_td.get_text())),
                    int(re.sub(r'\D', '', fail_td.get_text())),
                )
            except ValueError:
                pass

        # Strategy 3: Any table row whose text contains "All Tests" or "Total"
        for tr in soup.find_all('tr'):
            row_text = tr.get_text(' ', strip=True).lower()
            if 'all tests' in row_text or re.search(r'\btotal\b', row_text):
                nums = re.findall(r'\b(\d+)\b', tr.get_text())
                if len(nums) >= 2:
                    try:
                        return int(nums[0]), int(nums[1])
                    except ValueError:
                        pass

        # Strategy 4: Elements with explicit pass / fail CSS classes
        for tag in ('td', 'span', 'div', 'p'):
            pass_el = soup.find(tag, class_=re.compile(r'\bpass\b', re.I))
            fail_el = soup.find(tag, class_=re.compile(r'\bfail\b', re.I))
            if pass_el and fail_el:
                p_m = re.search(r'\d+', pass_el.get_text())
                f_m = re.search(r'\d+', fail_el.get_text())
                if p_m and f_m:
                    return int(p_m.group()), int(f_m.group())

        text = soup.get_text(' ')
    except ImportError:
        text = html_content

    # --- Strategy 5: Regex on plain text ---
    for pattern in (
        r'(\d+)\s+passed[,\s]+(\d+)\s+failed',
        r'pass(?:ed)?\s*[:\-]?\s*(\d+)\D{1,30}?fail(?:ed)?\s*[:\-]?\s*(\d+)',
        r'PASS\D{0,10}(\d+)\D{0,30}FAIL\D{0,10}(\d+)',
    ):
        m = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
        if m:
            try:
                return int(m.group(1)), int(m.group(2))
            except (ValueError, IndexError):
                pass

    return None, None


def parse_stats_payload(stats_payload):
    payload = stats_payload.strip()
    if payload.startswith('window.output'):
        payload = payload.split('=', 1)[-1].strip().rstrip(';')
    return json.loads(payload)


def failed_msit_ids_from_stats_payload(stats_payload):
    try:
        stats = parse_stats_payload(stats_payload)
    except (json.JSONDecodeError, TypeError, ValueError):
        stats = None

    failed_ids = set()
    if isinstance(stats, list) and len(stats) > 1 and isinstance(stats[1], list):
        for entry in stats[1]:
            if not isinstance(entry, dict):
                continue
            label = str(entry.get('label', '')).strip().upper()
            try:
                fail_count = int(entry.get('fail', 0))
            except (TypeError, ValueError):
                fail_count = 0
            if fail_count > 0:
                failed_ids.update(extract_msit_ids(label))
        if failed_ids:
            return sorted(failed_ids)

    regex_matches = re.findall(
        r'"fail"\s*:\s*([1-9]\d*)[^{}]{0,250}?"label"\s*:\s*"(MSIT-\d+)"',
        stats_payload,
        re.IGNORECASE,
    )
    if regex_matches:
        return sorted({issue.upper() for _fail, issue in regex_matches})

    regex_matches = re.findall(
        r'"label"\s*:\s*"(MSIT-\d+)"[^{}]{0,250}?"fail"\s*:\s*([1-9]\d*)',
        stats_payload,
        re.IGNORECASE,
    )
    return sorted({issue.upper() for issue, _fail in regex_matches})


def extract_failed_msit_ids_remote(ssh, html_path):
    cmd = f"grep -m1 'window.output\\[\"stats\"\\]' '{html_path}' 2>/dev/null"
    try:
        _, stdout, _ = ssh.exec_command(cmd, timeout=15)
        line = stdout.read().decode('utf-8', errors='replace').strip()
        if not line:
            return []
        return failed_msit_ids_from_stats_payload(line)
    except Exception:
        return []


def extract_failed_msit_ids_from_html(html_content):
    stats_match = re.search(
        r'window\.output\s*\[\s*["\']stats["\']\s*\]\s*=\s*(\[\[.*?\]\])\s*;',
        html_content,
        re.DOTALL,
    )
    if stats_match:
        failed_ids = failed_msit_ids_from_stats_payload(stats_match.group(1))
        if failed_ids:
            return failed_ids

    failed_ids = failed_msit_ids_from_stats_payload(html_content)
    if failed_ids:
        return failed_ids

    return extract_failed_msit_ids_from_gala_html(html_content)


def extract_failed_msit_ids_from_gala_html(html_content):
    failed_ids = set()

    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_content, 'html.parser')
        for row in soup.find_all('tr'):
            row_text = row.get_text(' ', strip=True)
            if not row_text or 'FAIL' not in row_text.upper():
                continue
            failed_ids.update(extract_msit_ids(row_text))
        if failed_ids:
            return sorted(failed_ids)
    except ImportError:
        pass

    row_pattern = re.compile(
        r'<tr[^>]*>.*?<li>\s*(MSIT-\d+)\s*</li>.*?>\s*FAIL\s*<',
        re.IGNORECASE | re.DOTALL,
    )
    return sorted({match.upper() for match in row_pattern.findall(html_content)})


def extract_issue_keys(value):
    matches = set()
    if isinstance(value, dict):
        for child in value.values():
            matches.update(extract_issue_keys(child))
    elif isinstance(value, list):
        for item in value:
            matches.update(extract_issue_keys(item))
    elif isinstance(value, str):
        matches.update(match.upper() for match in ISSUE_KEY_RE.findall(value))
    return matches


def extract_msit_ids(value):
    matches = set()
    if isinstance(value, dict):
        for child in value.values():
            matches.update(extract_msit_ids(child))
    elif isinstance(value, list):
        for item in value:
            matches.update(extract_msit_ids(item))
    elif isinstance(value, str):
        matches.update(match.upper() for match in MSIT_ID_RE.findall(value))
    return matches


def parse_cycle_datetime(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000 if value > 10**11 else value)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass

    for fmt in (
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%dT%H:%M:%S',
        '%d-%b-%Y %H:%M:%S',
        '%d/%b/%y %H:%M',
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def extract_cycle_id(cycle):
    return cycle.get(
        'cycleId',
        cycle.get('testCycleId', cycle.get('ID', cycle.get('id')))
    )


def cycle_sort_key(cycle):
    timestamp = None
    for key in (
        'updatedDate', 'updatedOn', 'modifiedDate', 'modifiedOn',
        'endDate', 'endTime', 'createdDate', 'createdOn',
        'cycleStartedDate', 'startDate', 'startTime'
    ):
        if key in cycle:
            timestamp = parse_cycle_datetime(cycle.get(key))
            if timestamp is not None:
                break

    cycle_id = extract_cycle_id(cycle)
    try:
        numeric_id = int(cycle_id)
    except (TypeError, ValueError):
        numeric_id = -1
    return (timestamp or datetime.min, numeric_id)


def collect_cycle_candidates(value):
    cycles = []
    if isinstance(value, dict):
        cycle_id = extract_cycle_id(value)
        if cycle_id is not None:
            keys_lower = {key.lower() for key in value.keys()}
            if (
                'cycleid' in keys_lower
                or 'testcycleid' in keys_lower
                or 'cyclename' in keys_lower
                or 'id' in keys_lower and 'cyclestarteddate' in keys_lower
            ):
                cycles.append(value)
        for child in value.values():
            cycles.extend(collect_cycle_candidates(child))
    elif isinstance(value, list):
        for item in value:
            cycles.extend(collect_cycle_candidates(item))
    return cycles


def latest_test_cycle_id(test_plan_key):
    # The /cycles endpoint returns cycles sorted newest-first by the API itself.
    # We trust that order (first entry = most recent) to avoid picking a wrong
    # twin cycle when two cycles share nearly identical timestamps.
    primary = f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}/cycles'
    fallbacks = [
        f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}/cycle',
        f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}',
    ]

    for endpoint in [primary] + fallbacks:
        try:
            payload = fetch_json(endpoint)
        except (urllib_error.URLError, urllib_error.HTTPError, json.JSONDecodeError, ValueError):
            continue

        # For a list response (/cycles), return the ID of the FIRST entry
        # (the API already sorts newest-first).
        if isinstance(payload, list):
            for entry in payload:
                cycle_id = extract_cycle_id(entry)
                if cycle_id is not None:
                    return str(cycle_id).strip()

        # For a dict response, pull the cycle ID directly.
        if isinstance(payload, dict):
            cycle_id = extract_cycle_id(payload)
            if cycle_id is not None:
                return str(cycle_id).strip()

    return None


def fetch_synapse_cycle_payload(test_plan_key, cycle_name, cycle_id):
    """Fetch the most useful available result payload for one cycle."""
    encoded_cycle_name = urllib_parse.quote(str(cycle_name), safe='')
    endpoints = [
        f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}/cycle/{encoded_cycle_name}/testRuns',
        f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}/cycle/{cycle_id}',
        f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}/cycle/{cycle_id}/testCases',
        f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}/cycle/{cycle_id}/testcases',
        f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}/cycle/{cycle_id}/results',
    ]
    for endpoint in endpoints:
        try:
            return fetch_json(endpoint)
        except (urllib_error.URLError, urllib_error.HTTPError, json.JSONDecodeError, ValueError):
            continue
    return None


def cycle_execution_counts(payload):
    """Extract pass/fail/not-tested counts from common SynapseRT cycle response shapes."""
    aggregate = []

    def first_int(lowered, keys):
        for key in keys:
            if key in lowered:
                try:
                    return int(lowered[key])
                except (TypeError, ValueError):
                    return 0
        return None

    def walk(value):
        if isinstance(value, dict):
            lowered = {str(key).lower(): item for key, item in value.items()}
            pass_value = first_int(lowered, ('pass', 'passed', 'passedcount'))
            fail_value = first_int(lowered, ('fail', 'failed', 'failedcount'))
            not_tested_value = first_int(lowered, (
                'not tested', 'nottested', 'not_tested', 'not tested count',
                'nottestedcount', 'not_tested_count', 'not executed', 'notexecuted',
                'not_executed', 'not executed count', 'notexecutedcount',
                'not_executed_count', 'unexecuted', 'unexecutedcount', 'todo',
                'todocount', 'to do', 'not run', 'notrun', 'notruncount',
            ))
            label = str(lowered.get('label', lowered.get('name', ''))).lower()
            if pass_value is not None and fail_value is not None:
                counts = (pass_value, fail_value, not_tested_value or 0)
                if 'all' in label or 'total' in label or 'summary' in label:
                    aggregate.append(counts)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(payload)
    if aggregate:
        return aggregate[0]

    passed = failed = not_tested = 0

    def count_statuses(value):
        nonlocal passed, failed, not_tested
        if isinstance(value, dict):
            status = str(value.get('status', value.get('executionStatus', value.get('testStatus', '')))).strip().upper()
            if status in {'PASS', 'PASSED', 'SUCCESS'}:
                passed += 1
            elif status in {'FAIL', 'FAILED', 'ERROR'}:
                failed += 1
            elif status in {'NOT TESTED', 'NOT_TESTED', 'NOTTESTED', 'NOT EXECUTED', 'NOT_EXECUTED', 'NOTEXECUTED', 'UNEXECUTED', 'UNTESTED', 'TODO', 'TO DO', 'NOT RUN', 'NOT_RUN', 'NOTRUN', 'PENDING'}:
                not_tested += 1
            for child in value.values():
                count_statuses(child)
        elif isinstance(value, list):
            for child in value:
                count_statuses(child)

    count_statuses(payload)
    return passed, failed, not_tested


def cycle_bugs_info(test_runs, cycle_defect_keys):
    """Group cycle-linked bugs by the failed test cases affected by each bug."""
    cycle_defect_keys = {
        str(key).strip().upper() for key in (cycle_defect_keys or []) if key
    }
    bug_to_testcases = {}
    for test_run in (test_runs if isinstance(test_runs, list) else []):
        if not isinstance(test_run, dict):
            continue
        status = str(
            test_run.get('status', test_run.get('executionStatus', ''))
        ).strip().upper()
        if status not in {'FAIL', 'FAILED', 'ERROR'}:
            continue
        testcase_keys = extract_msit_ids(
            test_run.get('testCaseKey') or test_run.get('testcaseKey') or test_run
        )
        if not testcase_keys:
            continue
        bug_keys = {
            key for key in extract_issue_keys(test_run.get('bugs') or [])
            if not key.startswith(f'{JIRA_PROJECT_KEY}-')
            and (not cycle_defect_keys or key in cycle_defect_keys)
        }
        for bug_key in bug_keys:
            bug_to_testcases.setdefault(bug_key, set()).update(testcase_keys)
    return [
        {
            'bug_id': bug_key,
            'affected_count': len(testcase_keys),
            'tc_ids': sorted(testcase_keys),
        }
        for bug_key, testcase_keys in sorted(bug_to_testcases.items())
    ]


def format_cycle_date(cycle):
    timestamp = parse_cycle_datetime(
        cycle.get('cycleStartedDate') or cycle.get('startDate') or cycle.get('createdDate')
    )
    return timestamp.strftime('%d-%m-%Y') if timestamp else '-'


def get_sit_summary_payload(cycle_count=1):
    cycle_count = max(1, min(int(cycle_count), 365))
    plans = []
    for plan in SIT_SUMMARY_PLANS:
        try:
            cycles_payload = fetch_json(
                f"{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{plan['key']}/cycles"
            )
            cycles = [item for item in cycles_payload if isinstance(item, dict)] if isinstance(cycles_payload, list) else collect_cycle_candidates(cycles_payload)
            unique_cycles = {str(extract_cycle_id(cycle)): cycle for cycle in cycles if extract_cycle_id(cycle) is not None}
            cycles = sorted(unique_cycles.values(), key=cycle_sort_key, reverse=True)[:cycle_count]
            rows = []
            for cycle in cycles:
                cycle_id = str(extract_cycle_id(cycle))
                cycle_name = cycle.get('cycleName') or cycle.get('name') or f'Cycle {cycle_id}'
                detail = fetch_synapse_cycle_payload(plan['key'], cycle_name, cycle_id)
                passed, failed, not_tested = cycle_execution_counts(detail)
                defects = []
                try:
                    defect_payload = fetch_json(
                        f"{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{plan['key']}/cycle/{cycle_id}/defects"
                    )
                    defects = sorted(get_cycle_defect_keys(defect_payload))
                except (urllib_error.URLError, urllib_error.HTTPError, json.JSONDecodeError, ValueError):
                    pass
                total = passed + failed + not_tested
                rows.append({
                    'cycle_id': cycle_id,
                    'cycle_name': cycle_name,
                    'date': format_cycle_date(cycle),
                    'total': total,
                    'passed': passed,
                    'failed': failed,
                    'not_tested': not_tested,
                    'pass_percent': round(passed / total * 100, 2) if total else 0,
                    'bugs': defects,
                    'bugs_info': cycle_bugs_info(detail, defects),
                    'status': cycle.get('status') or ('COMPLETED' if detail is not None else 'UNKNOWN'),
                })
            plans.append({**plan, 'cycles': rows})
        except Exception as exc:
            plans.append({**plan, 'cycles': [], 'error': str(exc)})
    return {'plans': plans, 'cycle_count': cycle_count, 'generated_at': now_ist()}


def record_defect_association(record, defect_map):
    if not isinstance(record, dict):
        return

    testcase_values = []
    defect_values = []
    has_defect_field = False

    for key, value in record.items():
        key_lower = key.lower()
        if 'testcase' in key_lower or key_lower in {'member', 'members', 'issue', 'issues'}:
            testcase_values.append(value)
        if 'defect' in key_lower or 'bug' in key_lower:
            defect_values.append(value)
            has_defect_field = True

    testcase_ids = set()
    for value in testcase_values:
        testcase_ids.update(extract_msit_ids(value))

    defect_ids = set()
    for value in defect_values:
        defect_ids.update(extract_issue_keys(value))
    defect_ids = {issue for issue in defect_ids if not issue.startswith(f'{JIRA_PROJECT_KEY}-')}

    key_value = str(record.get('key', '')).strip().upper()
    if not testcase_ids and MSIT_ID_RE.fullmatch(key_value):
        testcase_ids.add(key_value)

    if not defect_ids and has_defect_field:
        defect_ids = {
            issue for issue in extract_issue_keys(record)
            if not issue.startswith(f'{JIRA_PROJECT_KEY}-')
        }

    if testcase_ids and defect_ids:
        for testcase_id in testcase_ids:
            defect_map.setdefault(testcase_id, set()).update(defect_ids)


def build_cycle_defect_map(payload):
    defect_map = {}

    def walk(value):
        if isinstance(value, dict):
            record_defect_association(value, defect_map)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(payload)
    return {key: sorted(values) for key, values in defect_map.items()}


def latest_cycle_defect_map(test_plan_key):
    now = monotonic()
    with BUG_CACHE_LOCK:
        if BUG_CACHE['plan_key'] == test_plan_key and BUG_CACHE['expires_at'] > now:
            return (
                BUG_CACHE['cycle_id'],
                BUG_CACHE['_cycle_defects_payload'],
                BUG_CACHE['error'],
            )

    cycle_id = latest_test_cycle_id(test_plan_key)
    if not cycle_id:
        error = 'Could not determine the latest SynapseRT test cycle'
        with BUG_CACHE_LOCK:
            BUG_CACHE.update({
                'expires_at': now + BUG_CACHE_TTL_SECONDS,
                'plan_key': test_plan_key,
                'cycle_id': None,
                '_cycle_defects_payload': [],
                'defect_map': {},
                'error': error,
            })
        return None, [], error

    try:
        payload = fetch_json(
            f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}/cycle/{cycle_id}/defects'
        )
        error = None
    except (urllib_error.URLError, urllib_error.HTTPError, json.JSONDecodeError, ValueError) as exc:
        payload = []
        error = f'SynapseRT defects lookup failed: {exc}'

    if error is None:
        defect_map = None  # populated later once we know failed_msit_ids
    else:
        defect_map = {}
    with BUG_CACHE_LOCK:
        BUG_CACHE.update({
            'expires_at': now + BUG_CACHE_TTL_SECONDS,
            'plan_key': test_plan_key,
            'cycle_id': cycle_id,
            '_cycle_defects_payload': payload,
            'defect_map': defect_map or {},
            'error': error,
        })
    return cycle_id, payload, error


def get_cycle_defect_keys(cycle_defects_payload):
    """Return the set of unique CSDMS defect keys present in a cycle's defects payload."""
    return {
        str(entry.get('key', '')).strip().upper()
        for entry in (cycle_defects_payload if isinstance(cycle_defects_payload, list) else [])
        if isinstance(entry, dict) and entry.get('key')
        and not str(entry.get('key', '')).strip().upper().startswith(
            '{}-'.format(JIRA_PROJECT_KEY)
        )
    }


def build_cycle_testcase_bug_map(failed_msit_ids, cycle_defect_keys):
    """Build a testcase→[bug_ids] map.

    Direction: start from failed MSIT IDs → JQL find CSDMS defects whose
    'TestCase ID' field references each MSIT ID → keep only bugs that are
    present in the current test cycle's defect list.

    Returns: {msit_id: sorted([csdms_bug_id, ...]), ...}
    """
    if not failed_msit_ids or not cycle_defect_keys:
        return {}

    testcase_field_id = get_testcase_field_id()
    defect_map = {}
    for batch in chunked(sorted(set(failed_msit_ids)), 25):
        or_clauses = ' OR '.join(
            '"{}" ~ "{}"'.format(JIRA_TESTCASE_FIELD_NAME, mid) for mid in batch
        )
        jql = 'project = CSDMS AND ({}) ORDER BY updated DESC'.format(or_clauses)
        query = urllib_parse.urlencode({
            'jql': jql,
            'fields': 'key,{}'.format(testcase_field_id),
            'maxResults': 200,
        })
        try:
            payload = fetch_json(
                '{}/rest/api/2/search?{}'.format(JIRA_BASE_URL, query)
            )
        except (urllib_error.URLError, urllib_error.HTTPError,
                json.JSONDecodeError, ValueError):
            continue

        for issue in payload.get('issues', []):
            if not isinstance(issue, dict):
                continue
            defect_key = str(issue.get('key', '')).strip().upper()
            # Only include bugs that belong to the current cycle
            if not defect_key or defect_key not in cycle_defect_keys:
                continue
            tc_value = str(
                issue.get('fields', {}).get(testcase_field_id) or ''
            )
            for msit_id in extract_msit_ids(tc_value):
                if msit_id in failed_msit_ids:
                    defect_map.setdefault(msit_id, set()).add(defect_key)

    return {msit_id: sorted(bugs) for msit_id, bugs in defect_map.items()}


def make_bugs_info(failed_msit_ids, tc_bug_map):
    """Group bugs by bug_id; count how many failing TCs in this suite link to each bug.

    Returns a list of dicts sorted by bug_id:
      [{"bug_id": "CSDMS-xxx", "affected_count": N, "tc_ids": ["MSIT-1", ...]}, ...]
    """
    bug_to_tcs = {}
    for msit_id in (failed_msit_ids or []):
        for bug_id in tc_bug_map.get(msit_id, []):
            bug_to_tcs.setdefault(bug_id, []).append(msit_id)
    return [
        {'bug_id': bug_id, 'affected_count': len(tc_ids), 'tc_ids': sorted(tc_ids)}
        for bug_id, tc_ids in sorted(bug_to_tcs.items())
    ]


def filter_failed_tc_bug_map(tc_bug_map, failed_msit_ids):
    """Keep only failed MSIT IDs and normalize mapped bug keys."""
    failed_set = {msit_id.upper() for msit_id in (failed_msit_ids or []) if msit_id}
    if not failed_set or not isinstance(tc_bug_map, dict):
        return {}

    filtered = {}
    for msit_id, bug_ids in tc_bug_map.items():
        key = str(msit_id).strip().upper()
        if key not in failed_set:
            continue
        bugs = sorted({
            str(bug_id).strip().upper()
            for bug_id in (bug_ids or [])
            if bug_id
        })
        if bugs:
            filtered[key] = bugs
    return filtered


def fetch_synapse_testcase_defects(msit_keys):
    """Query SynapseRT directly for all defects linked to each MSIT test case.

    Uses /rest/synapse/latest/public/testCase/{key}/defects which returns every
    defect associated with a test case in SynapseRT regardless of whether the
    CSDMS defect's 'TestCase ID' JIRA field has been set.

    Returns: {msit_key: [defect_key, ...], ...}
    """
    defect_map = {}
    endpoint_templates = [
        '{}/rest/synapse/latest/public/testCase/{}/defects',
        '{}/rest/synapse/latest/public/testcase/{}/defects',
    ]
    for msit_key in (msit_keys or []):
        key = str(msit_key).strip().upper()
        if not key:
            continue
        payload = None
        for template in endpoint_templates:
            url = template.format(JIRA_BASE_URL, urllib_parse.quote(key, safe=''))
            try:
                payload = fetch_json(url)
                break
            except (urllib_error.URLError, urllib_error.HTTPError,
                    json.JSONDecodeError, ValueError):
                payload = None
        if payload is None:
            continue

        entries = payload if isinstance(payload, list) else (
            payload.get('defects') or payload.get('bugs') or payload.get('issues') or []
            if isinstance(payload, dict) else []
        )
        defects = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            defect_key = str(entry.get('key', '')).strip().upper()
            if defect_key and not defect_key.startswith('{}-'.format(JIRA_PROJECT_KEY)):
                defects.append(defect_key)
        if defects:
            defect_map[key] = sorted(set(defects))
    return defect_map


def fetch_jira_testcase_issue_links(msit_keys, cycle_defect_keys=None):
    """Read linked Jira defects from the testcase issues themselves.

    This is a resilient fallback when the Synapse public testcase-defects
    endpoint is unavailable. Only CSDMS-like defect keys are returned.
    When cycle_defect_keys is provided, results are restricted to that cycle.
    """
    if not msit_keys:
        return {}

    cycle_key_filter = {
        str(key).strip().upper() for key in (cycle_defect_keys or []) if key
    }
    issues = fetch_issue_details_by_keys(sorted(set(msit_keys)), ['issuelinks'])

    defect_map = {}
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        testcase_key = str(issue.get('key', '')).strip().upper()
        if not testcase_key:
            continue

        linked_keys = set()
        for link in issue.get('fields', {}).get('issuelinks') or []:
            if not isinstance(link, dict):
                continue
            for side in ('outwardIssue', 'inwardIssue'):
                linked_issue = link.get(side)
                if not isinstance(linked_issue, dict):
                    continue
                linked_key = str(linked_issue.get('key', '')).strip().upper()
                if not linked_key or linked_key.startswith(f'{JIRA_PROJECT_KEY}-'):
                    continue
                if cycle_key_filter and linked_key not in cycle_key_filter:
                    continue
                linked_keys.add(linked_key)

        if linked_keys:
            defect_map[testcase_key] = sorted(linked_keys)

    return defect_map


def merge_bug_maps(*maps):
    """Merge multiple {msit_id: [defect_key]} dicts, deduplicating defect keys."""
    merged = {}
    for m in maps:
        if not isinstance(m, dict):
            continue
        for msit_id, bugs in m.items():
            key = str(msit_id).strip().upper()
            merged.setdefault(key, set()).update(bugs or [])
    return {k: sorted(v) for k, v in merged.items()}


def latest_plan_test_run_bug_map(test_plan_key):
    """Map failed testcase IDs to bugs embedded in the plan's latest test runs."""
    try:
        cycles_payload = fetch_json(
            f'{JIRA_BASE_URL}/rest/synapse/latest/public/testPlan/{test_plan_key}/cycles'
        )
        cycles = (
            [cycle for cycle in cycles_payload if isinstance(cycle, dict)]
            if isinstance(cycles_payload, list)
            else collect_cycle_candidates(cycles_payload)
        )
        if not cycles:
            return None, {}, 'No SynapseRT test cycles found'
        latest_cycle = sorted(cycles, key=cycle_sort_key, reverse=True)[0]
        cycle_id = str(extract_cycle_id(latest_cycle))
        cycle_name = (
            latest_cycle.get('cycleName') or latest_cycle.get('name')
            or f'Cycle {cycle_id}'
        )
        test_runs = fetch_synapse_cycle_payload(test_plan_key, cycle_name, cycle_id)
        if not isinstance(test_runs, list):
            return cycle_id, {}, 'Latest SynapseRT cycle has no test-run list'

        testcase_bug_map = {}
        for test_run in test_runs:
            if not isinstance(test_run, dict):
                continue
            status = str(
                test_run.get('status', test_run.get('executionStatus', ''))
            ).strip().upper()
            if status not in {'FAIL', 'FAILED', 'ERROR'}:
                continue
            testcase_ids = extract_msit_ids(
                test_run.get('testCaseKey') or test_run.get('testcaseKey') or test_run
            )
            bug_ids = {
                bug_id for bug_id in extract_issue_keys(test_run.get('bugs') or [])
                if not bug_id.startswith(f'{JIRA_PROJECT_KEY}-')
            }
            for testcase_id in testcase_ids:
                testcase_bug_map.setdefault(testcase_id, set()).update(bug_ids)
        return cycle_id, {
            testcase_id: sorted(bug_ids)
            for testcase_id, bug_ids in testcase_bug_map.items() if bug_ids
        }, None
    except Exception as exc:
        return None, {}, f'SynapseRT test-run bug lookup failed: {exc}'


def enrich_results_with_bug_info(results):
    suites_with_failures = [
        result for result in results
        if result.get('execution_state') == 'completed' and result.get('failed')
    ]
    if not suites_with_failures:
        return results

    # Collect all RF-extracted failed MSIT IDs (empty for suites that label
    # tests by function name instead of MSIT ID).
    all_rf_failed_ids = {
        mid
        for result in suites_with_failures
        for mid in (result.get('failed_msit_ids') or [])
    }

    direct_cycle_id, direct_bug_map, direct_error = latest_plan_test_run_bug_map(
        JIRA_TEST_PLAN_ID
    )
    cycle_id, cycle_defects_payload, lookup_error = latest_cycle_defect_map(JIRA_TEST_PLAN_ID)

    # Build mapping from latest cycle defects and keep it cached per cycle.
    # Keep this path cycle-scoped and batched to avoid dashboard slowdowns.
    tc_bug_map = {
        testcase_id: bug_ids
        for testcase_id, bug_ids in direct_bug_map.items()
        if testcase_id in all_rf_failed_ids
    }
    failed_upper = {mid.upper() for mid in all_rf_failed_ids}
    if all_rf_failed_ids and cycle_defects_payload:
        cached_map = None
        with BUG_CACHE_LOCK:
            if BUG_CACHE.get('plan_key') == JIRA_TEST_PLAN_ID:
                cached_map = BUG_CACHE.get('defect_map') or None
        if cached_map:
            fallback_map = {k: v for k, v in cached_map.items() if k in failed_upper}
        else:
            try:
                field_map = build_latest_cycle_defect_map(cycle_defects_payload, None)
            except Exception:
                field_map = {}
            try:
                scan_map = build_cycle_full_issue_scan_map(cycle_defects_payload, None)
            except Exception:
                scan_map = {}
            full_map = merge_bug_maps(field_map, scan_map)
            with BUG_CACHE_LOCK:
                if BUG_CACHE.get('plan_key') == JIRA_TEST_PLAN_ID:
                    BUG_CACHE['defect_map'] = full_map
            fallback_map = {k: v for k, v in full_map.items() if k in failed_upper}
        tc_bug_map = merge_bug_maps(tc_bug_map, fallback_map)

    for result in suites_with_failures:
        result['bugs_cycle_id'] = direct_cycle_id or cycle_id
        result['bugs_info'] = make_bugs_info(
            result.get('failed_msit_ids') or [], tc_bug_map
        )
        if not result['bugs_info'] and (direct_error or lookup_error):
            result['bugs_error'] = direct_error or lookup_error

    return results


def chunked(items, size):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def fetch_issue_details_by_keys(issue_keys, field_ids):
    if not issue_keys:
        return []

    requested_fields = ','.join(sorted(set(['key'] + [field_id for field_id in field_ids if field_id])))
    issues = []
    for batch in chunked(issue_keys, 50):
        quoted_keys = ','.join('"{}"'.format(key) for key in batch)
        jql = f'key in ({quoted_keys})'
        query = urllib_parse.urlencode({
            'jql': jql,
            'fields': requested_fields,
            'maxResults': len(batch),
        })
        url = f'{JIRA_BASE_URL}/rest/api/2/search?{query}'
        payload = fetch_json(url)
        issues.extend(payload.get('issues', []))
    return issues


def fetch_issue_details_by_keys_all_fields(issue_keys):
    if not issue_keys:
        return []

    issues = []
    for batch in chunked(issue_keys, 25):
        quoted_keys = ','.join('"{}"'.format(key) for key in batch)
        jql = f'key in ({quoted_keys})'
        query = urllib_parse.urlencode({
            'jql': jql,
            'maxResults': len(batch),
        })
        url = f'{JIRA_BASE_URL}/rest/api/2/search?{query}'
        payload = fetch_json(url)
        issues.extend(payload.get('issues', []))
    return issues


def build_cycle_full_issue_scan_map(cycle_defects_payload, failed_msit_ids=None):
    """Map cycle defect keys back to failed MSIT IDs using the full defect issues."""
    if not isinstance(cycle_defects_payload, list):
        return {}

    cycle_defect_keys = sorted({
        str(entry.get('key', '')).strip().upper()
        for entry in cycle_defects_payload
        if isinstance(entry, dict) and entry.get('key')
        and not str(entry.get('key', '')).strip().upper().startswith(
            '{}-'.format(JIRA_PROJECT_KEY)
        )
    })
    if not cycle_defect_keys:
        return {}

    failed_set = None if failed_msit_ids is None else {
        str(msit_id).strip().upper() for msit_id in failed_msit_ids if msit_id
    }
    defect_map = {}
    for issue in fetch_issue_details_by_keys_all_fields(cycle_defect_keys):
        if not isinstance(issue, dict):
            continue
        defect_key = str(issue.get('key', '')).strip().upper()
        if not defect_key:
            continue

        for msit_id in extract_msit_ids(issue):
            if failed_set is None or msit_id in failed_set:
                defect_map.setdefault(msit_id, set()).add(defect_key)

    return {msit_id: sorted(bugs) for msit_id, bugs in defect_map.items()}


def build_latest_cycle_defect_map(cycle_defects_payload, failed_msit_ids=None):
    """Build a testcase→[bug_ids] map restricted to the current test cycle.

    Flow:
      1. Extract the unique CSDMS defect keys from the cycle's /defects payload
         (these are the ONLY bugs that belong to this cycle).
      2. Fetch each defect's 'TestCase ID' field (customfield_10310) from JIRA.
      3. Parse MSIT IDs out of that field and match against the failed_msit_ids set.

    Only MSIT testcases that have a linked defect IN the current cycle appear in
    the result. Failed testcases that are not part of this cycle (i.e. no linked
    defect appears in the cycle defect list) are silently skipped → shown as '—'.
    """
    if not isinstance(cycle_defects_payload, list):
        if isinstance(cycle_defects_payload, dict):
            return build_cycle_defect_map(cycle_defects_payload)
        return {}

    # Step 1 — unique CSDMS defect keys in this cycle
    cycle_defect_keys = sorted({
        str(entry.get('key', '')).strip().upper()
        for entry in cycle_defects_payload
        if isinstance(entry, dict) and entry.get('key')
        and not str(entry.get('key', '')).strip().upper().startswith(
            '{}-'.format(JIRA_PROJECT_KEY)
        )
    })
    if not cycle_defect_keys:
        return {}

    # Step 2 — fetch TestCase ID field for every cycle defect
    testcase_field_id = get_testcase_field_id()
    issues = fetch_issue_details_by_keys(cycle_defect_keys, [testcase_field_id])

    # Step 3 — build MSIT → [cycle_defect_keys] mapping
    defect_map = {}
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        defect_key = str(issue.get('key', '')).strip().upper()
        if not defect_key:
            continue
        tc_value = str(
            issue.get('fields', {}).get(testcase_field_id) or ''
        )
        for msit_id in extract_msit_ids(tc_value):
            if failed_msit_ids is None or msit_id in failed_msit_ids:
                defect_map.setdefault(msit_id, set()).add(defect_key)

    return {msit_id: sorted(bugs) for msit_id, bugs in defect_map.items()}


# ---------------------------------------------------------------------------
# XML file parser  (Robot Framework output.xml)
# ---------------------------------------------------------------------------

def parse_xml_content(xml_bytes):
    """
    Parse a Robot Framework output XML.
    Returns (passed, failed).
    """
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return 0, 0

    # Preferred path: <statistics><total><stat pass="N" fail="M">
    for stat in root.findall('.//statistics/total/stat'):
        p = stat.get('pass')
        f = stat.get('fail')
        if p is not None:
            return int(p), int(f or 0)

    # Fallback: count <test><status status="PASS|FAIL"> elements
    passed = sum(
        1 for s in root.findall('.//test/status') if s.get('status') == 'PASS'
    )
    failed = sum(
        1 for s in root.findall('.//test/status') if s.get('status') == 'FAIL'
    )
    return passed, failed


def normalize_runtime_xml_group_key(filename):
    """Build a stable grouping key so rolling snapshot XMLs collapse to one stream.

    Running suites often produce multiple interim XML files for the same flow.
    Grouping by a normalized name lets us keep only the latest file per stream
    instead of summing every historical snapshot.
    """
    name = (filename or '').lower().strip()
    if name.endswith('.xml'):
        name = name[:-4]

    # Remove common timestamp tokens that make snapshots look unique.
    name = re.sub(r'\d{8}[\-_]?\d{6}', '', name)
    name = re.sub(r'\d{8}[\-_]?\d{4}', '', name)
    name = re.sub(r'\d{4}[\-_]\d{2}[\-_]\d{2}[\-_]\d{2}[\-_]\d{2}[\-_]\d{2}', '', name)
    name = re.sub(r'\d{4}[\-_]\d{2}[\-_]\d{2}', '', name)

    # Remove high-churn suffix tokens from RF/runner generated files.
    name = re.sub(r'(?:^|[_\-.])(output|result|log|report|tmp|partial)(?:$|[_\-.])', '_', name)
    name = re.sub(r'(?:^|[_\-.])(run|rerun|retry|attempt)\d*(?:$|[_\-.])', '_', name)

    # Normalize separators and trailing counters.
    name = re.sub(r'[^a-z0-9]+', '_', name)
    name = re.sub(r'_\d+$', '', name)
    name = re.sub(r'_+', '_', name).strip('_')
    return name or 'runtime_xml'


def aggregate_xml_files(sftp, logs_path, planned=0, suite_name=''):
    """
    Read all *.xml files in logs_path over SFTP and aggregate pass/fail counts.
    Returns (passed, failed, file_count).
    """
    try:
        entries = sftp.listdir(logs_path)
    except (IOError, OSError):
        return 0, 0, 0

    xml_files = [e for e in entries if e.lower().endswith('.xml')]

    # When an "aggregated" XML exists it already combines all per-config outputs.
    # Using it together with the individual XMLs would double-count every test.
    # Prefer the aggregated file(s); fall back to all XMLs only when none exist.
    aggregated = [e for e in xml_files if 'aggregated' in e.lower()]
    files_to_use = aggregated if aggregated else xml_files
    log_lines = []
    if not aggregated:
        ts = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')
        log_lines.append(
            f'[{ts}] suite={suite_name or "(unknown)"} mode=running logs_path={logs_path} '
            f'planned={planned} xml_found={len(xml_files)}'
        )

    total_pass = total_fail = processed = 0

    # For completed flows with aggregated XML, keep original direct summation.
    if aggregated:
        for fname in files_to_use:
            try:
                with sftp.open(f'{logs_path}/{fname}', 'rb') as fh:
                    content = fh.read()
                p, f = parse_xml_content(content)
                total_pass += p
                total_fail += f
                processed += 1
            except (IOError, OSError):
                continue
        return total_pass, total_fail, processed

    # Running flows: dedupe rolling snapshot XMLs by normalized stream key.
    grouped_latest = {}
    parsed_records = []
    for fname in files_to_use:
        path = f'{logs_path}/{fname}'
        try:
            with sftp.open(path, 'rb') as fh:
                content = fh.read()
            p, f = parse_xml_content(content)
            total = p + f
            try:
                mtime = getattr(sftp.stat(path), 'st_mtime', 0) or 0
            except (IOError, OSError):
                mtime = 0
            record = {
                'name': fname,
                'path': path,
                'pass': p,
                'fail': f,
                'total': total,
                'mtime': mtime,
            }
            parsed_records.append(record)
            log_lines.append(
                f'  parsed file={fname} mtime={mtime} pass={p} fail={f} total={total}'
            )
            key = normalize_runtime_xml_group_key(fname)
            prev = grouped_latest.get(key)
            if prev is None or mtime >= prev['mtime']:
                grouped_latest[key] = record
                log_lines.append(
                    f'  group-select key={key} chosen={fname} mtime={mtime}'
                )
        except (IOError, OSError):
            continue

    selected_records = list(grouped_latest.values())
    if not selected_records:
        log_lines.append('  result: selected_groups=0 total_executed=0 (no parseable files)')
        append_runtime_agg_log(log_lines)
        return 0, 0, 0

    total_pass = sum(item['pass'] for item in selected_records)
    total_fail = sum(item['fail'] for item in selected_records)
    processed = len(selected_records)
    total_exec = total_pass + total_fail
    log_lines.append(
        f'  dedup-summary selected_groups={processed} total_pass={total_pass} total_fail={total_fail} total_executed={total_exec}'
    )

    # Guardrail: if runtime sum is implausibly higher than planned, use the
    # latest plausible file as a fallback to avoid runaway double-counting.
    if planned and total_exec > max(planned * 2, planned + 50):
        plausible = [
            item for item in parsed_records
            if item['total'] > 0 and item['total'] <= max(planned * 2, planned + 50)
        ]
        pool = plausible if plausible else [item for item in parsed_records if item['total'] > 0]
        if pool:
            best = sorted(pool, key=lambda item: item['mtime'], reverse=True)[0]
            log_lines.append(
                f'  guardrail-triggered threshold={max(planned * 2, planned + 50)} '
                f'fallback_file={best["name"]} fallback_pass={best["pass"]} fallback_fail={best["fail"]} fallback_total={best["total"]}'
            )
            append_runtime_agg_log(log_lines)
            return best['pass'], best['fail'], 1

    append_runtime_agg_log(log_lines)
    return total_pass, total_fail, processed


# ---------------------------------------------------------------------------
# Remote stats extractor  (grep on server — avoids downloading large HTML)
# ---------------------------------------------------------------------------

def extract_stats_remote(ssh, html_path):
    """
    Run grep on the remote host to pull the window.output["stats"] line from
    an RF4+ HTML report without transferring the whole file over SFTP.
    Returns (passed, failed) or (None, None).
    """
    cmd = (
        r"grep -oP 'window\.output\[\"stats\"\]\s*=\s*\[\[\{[^\}]*\}' "
        f"'{html_path}' 2>/dev/null | head -1"
    )
    try:
        _, stdout, _ = ssh.exec_command(cmd, timeout=15)
        line = stdout.read().decode('utf-8', errors='replace').strip()
        if line:
            p = re.search(r'"pass"\s*:\s*(\d+)', line)
            f = re.search(r'"fail"\s*:\s*(\d+)', line)
            if p and f:
                return int(p.group(1)), int(f.group(1))
    except Exception:
        pass
    return None, None


# ---------------------------------------------------------------------------
# HTML report — generation date extractor
# ---------------------------------------------------------------------------

def extract_generated_date_remote(ssh, html_path):
    """
    Run grep on the remote host to extract the report generation date.
    Tries multiple strategies to handle different RF report formats.
    Returns a date string in DD-MMM-YY format or None.
    """
    commands = [
        # Strategy 1: visible page text  "20260604 14:18:18 UTC+05:30"  (most reliable)
        f"grep -oP '20\\d{{6}} \\d{{2}}:\\d{{2}}:\\d{{2}}' '{html_path}' 2>/dev/null | head -1",
        # Strategy 2: RF4+ JS  window.output["generated"] = "20260604 14:18:18";
        r"grep -oP 'window\.output\[\"generated\"\]\s*=\s*[\"\']\K[^\"\']+' "
        f"'{html_path}' 2>/dev/null | head -1",
    ]
    for cmd in commands:
        try:
            _, stdout, _ = ssh.exec_command(cmd, timeout=15)
            line = stdout.read().decode('utf-8', errors='replace').strip()
            if line:
                m = re.match(r'(\d{4})(\d{2})(\d{2})', line)
                if m:
                    dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                    return dt.strftime('%d-%b-%y')
        except Exception:
            pass
    return None


def parse_html_for_generated_date(html_content):
    """
    Parse HTML content to extract the report generation date.
    Tries multiple Robot Framework report formats.
    Returns a date string in DD-MMM-YY format or None.
    """
    # Strategy 1 (highest priority): visible page text near "Generated" label
    # Handles:  Generated\n20260604 14:18:18 UTC+05:30
    m = re.search(
        r'Generated.{0,300}?(20\d{2})(\d{2})(\d{2})\s+\d{2}:\d{2}:\d{2}',
        html_content, re.IGNORECASE | re.DOTALL
    )
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return dt.strftime('%d-%b-%y')
        except ValueError:
            pass

    # Strategy 2: any YYYYMMDD HH:MM:SS pattern in the file
    m = re.search(r'\b(20\d{2})(\d{2})(\d{2})\s+\d{2}:\d{2}:\d{2}\b', html_content)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return dt.strftime('%d-%b-%y')
        except ValueError:
            pass

    # Strategy 3: RF4+ JS  window.output["generated"] = "20260604 12:34:56";
    m = re.search(
        r'window\.output\s*\[\s*["\']generated["\']\s*\]\s*=\s*["\']([\d]{8})',
        html_content
    )
    if m:
        try:
            dt = datetime.strptime(m.group(1), '%Y%m%d')
            return dt.strftime('%d-%b-%y')
        except ValueError:
            pass

    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_content, 'html.parser')

        # Strategy 4: RF3  <p id="generated_time"> or <div id="generated">
        for el_id in ('generated_time', 'generated'):
            el = soup.find(id=el_id)
            if el:
                text = el.get_text(' ')
                m2 = re.search(r'(20\d{2})(\d{2})(\d{2})\s+\d{2}:\d{2}:\d{2}', text)
                if m2:
                    try:
                        dt = datetime(int(m2.group(1)), int(m2.group(2)), int(m2.group(3)))
                        return dt.strftime('%d-%b-%y')
                    except ValueError:
                        pass

        text = soup.get_text(' ')
    except ImportError:
        text = html_content

    # Strategy 5: regex on plain text — "Generated: YYYYMMDD" or "Generated: DD/MM/YYYY"
    for pat in (
        r'[Gg]enerat\w*[^:\n]{0,10}:\s*(\d{4})(\d{2})(\d{2})',
        r'[Gg]enerat\w*[^:\n]{0,10}:\s*(\d{2})[/\-\.](\d{2})[/\-\.](\d{4})',
    ):
        m3 = re.search(pat, text)
        if m3:
            try:
                g = m3.groups()
                if len(g[0]) == 4:
                    dt = datetime(int(g[0]), int(g[1]), int(g[2]))
                else:
                    dt = datetime(int(g[2]), int(g[1]), int(g[0]))
                return dt.strftime('%d-%b-%y')
            except (ValueError, IndexError):
                pass

    return None


# ---------------------------------------------------------------------------
# Per-server check
# ---------------------------------------------------------------------------

def check_server(server, mode=MODE_RUNTIME):
    """
    SSH into one server, determine execution state, and return a status dict.
    """
    logs_path = select_logs_path(server, mode)
    result = {
        'name': server.get('name', server['host']),
        'host': server['host'],
        'logs_path': logs_path or '',
        'execution_state': 'unknown',   # 'completed' | 'running' | 'unknown'
        'passed': 0,
        'failed': 0,
        'total': 0,
        'pass_percent': 0.0,
        'xml_count': 0,
        'status': 'ok',                 # 'ok' | 'error'
        'error': None,
        'html_report': None,            # filename of the HTML report found
        'execution_date': None,         # DD-MMM-YY; from report/generated timestamp or artifact mtime
        'planned': 0,                   # from planned_testcases.txt
        'failed_msit_ids': [],          # failed testcase IDs parsed from the completed report
        'bugs_info': [],                # [{test_case_id, bug_ids}] from the latest cycle
        'bugs_cycle_id': None,          # latest SynapseRT cycle used for bug lookup
        'bugs_error': None,
    }

    try:
        if not logs_path:
            raise ValueError(
                'No valid logs path configured for selected dashboard mode'
            )

        ssh = ssh_connect(server)
        sftp = ssh.open_sftp()

        exec_date = None  # populated for COMPLETED states that have an HTML report

        # Read planned_testcases.txt to get the total TC attempted count
        planned = 0
        planned_path = f"{logs_path}/planned_testcases.txt"
        if remote_file_exists(sftp, planned_path):
            try:
                with sftp.open(planned_path, 'r') as fh:
                    for line in fh.read().decode('utf-8', errors='replace').splitlines():
                        m = re.search(
                            r'Total Selected Test Cases for execution[^0-9]*(\d+)',
                            line, re.IGNORECASE
                        )
                        if m:
                            planned = int(m.group(1))
                            break
            except (IOError, OSError):
                pass

        # Check several possible "suite complete" HTML filenames in priority order.
        # log.html is preferred because it reliably embeds window.output["stats"].
        html_candidates = [
            'Agent-Log-Aggregated.html',
            'log.html',            
            'report.html',
        ]
        html_path = None
        for candidate in html_candidates:
            path = f"{logs_path}/{candidate}"
            if remote_file_exists(sftp, path):
                html_path = path
                break

        if html_path:
            # ---- Suite is COMPLETED ----
            result['execution_state'] = 'completed'
            result['html_report'] = html_path.split('/')[-1]
            html_content = None

            # Prefer execution-result XML timestamps when available (most stable
            # source of "last execution"), then fall back to HTML-generated date.
            try:
                entries = sftp.listdir(logs_path)
            except (IOError, OSError):
                entries = []

            agg_xmls = [
                e for e in entries
                if e.lower().endswith('.xml') and 'aggregated' in e.lower()
            ]
            if agg_xmls:
                exec_date = latest_remote_file_date(
                    sftp, logs_path, agg_xmls
                )
            else:
                # Extract report generation date via remote grep
                exec_date = extract_generated_date_remote(ssh, html_path)
                if exec_date is None:
                    # Fallback: report file modification time.
                    exec_date = remote_file_date(sftp, html_path)

            # Try fast remote grep first (avoids downloading large HTML files)
            passed, failed = extract_stats_remote(ssh, html_path)

            # Fallback: download and parse the HTML locally
            if passed is None:
                with sftp.open(html_path, 'r') as fh:
                    html_raw = fh.read()
                html_content = (
                    html_raw.decode('utf-8', errors='replace')
                    if isinstance(html_raw, bytes)
                    else html_raw
                )
                passed, failed = parse_html_for_stats(html_content)
                if exec_date is None:
                    exec_date = parse_html_for_generated_date(html_content)

            # Fallback: companion XML generated by rebot.
            # Only accept its result when it actually contains test data
            # (parse_xml_content always returns ints, never None; an empty /
            # in-progress XML returns (0, 0) which must NOT block the later
            # aggregate_xml_files fallback).
            if passed is None:
                for xml_name in ('result.xml', 'output.xml'):
                    xml_path = f"{logs_path}/{xml_name}"
                    if remote_file_exists(sftp, xml_path):
                        with sftp.open(xml_path, 'rb') as fh:
                            _cp, _cf = parse_xml_content(fh.read())
                        if _cp + _cf > 0:   # real test data found
                            passed, failed = _cp, _cf
                        # else: keep passed=None so aggregation fallback runs
                        break

            if passed is None:
                # HTML parsing failed — fall back to XML aggregation.
                # If an aggregated XML exists the run IS completed (it is the
                # completion marker); only revert to "running" when there is no
                # aggregated XML at all.
                passed, failed, xml_count = aggregate_xml_files(
                    sftp, logs_path, planned, result['name']
                )
                result['xml_count'] = xml_count
                if passed == 0 and failed == 0 and xml_count == 0:
                    passed = failed = 0
                try:
                    dir_ents = sftp.listdir(logs_path)
                    has_agg_xml = any(
                        e.lower().endswith('.xml') and 'aggregated' in e.lower()
                        for e in dir_ents
                    )
                except (IOError, OSError):
                    has_agg_xml = False
                if not has_agg_xml:
                    result['execution_state'] = 'running'
                    result['error'] = (
                        'HTML report found but pass/fail counts could not be parsed'
                    )

            if result['execution_state'] == 'completed' and failed > 0:
                failed_msit_ids = extract_failed_msit_ids_remote(ssh, html_path)
                if not failed_msit_ids and html_content is None:
                    with sftp.open(html_path, 'r') as fh:
                        html_raw = fh.read()
                    html_content = (
                        html_raw.decode('utf-8', errors='replace')
                        if isinstance(html_raw, bytes)
                        else html_raw
                    )
                if not failed_msit_ids and html_content is not None:
                    failed_msit_ids = extract_failed_msit_ids_from_html(html_content)
                result['failed_msit_ids'] = failed_msit_ids

        else:
            # No HTML report found.
            # Check for an aggregated XML — some setups (e.g. NSA) write
            # Agent-Output_aggregated_*.xml on completion instead of an HTML.
            try:
                entries = sftp.listdir(logs_path)
            except (IOError, OSError):
                entries = []

            agg_xmls = sorted(
                e for e in entries
                if e.lower().endswith('.xml') and 'aggregated' in e.lower()
            )

            if agg_xmls:
                # ---- Suite is COMPLETED (aggregated XML is the completion marker) ----
                result['execution_state'] = 'completed'
                exec_date = latest_remote_file_date(
                    sftp, logs_path, agg_xmls
                )
                passed = failed = 0
                for agg_xml in agg_xmls:
                    agg_xml_path = f"{logs_path}/{agg_xml}"
                    try:
                        with sftp.open(agg_xml_path, 'rb') as fh:
                            p, f = parse_xml_content(fh.read())
                        passed += p
                        failed += f
                    except (IOError, OSError):
                        continue
            else:
                # ---- Suite is still RUNNING (or not yet started) ----
                passed, failed, xml_count = aggregate_xml_files(
                    sftp, logs_path, planned, result['name']
                )
                result['xml_count'] = xml_count
                xml_entries = [e for e in entries if e.lower().endswith('.xml')]
                exec_date = latest_remote_file_date(
                    sftp, logs_path, xml_entries
                )
                if xml_count == 0:
                    # No XML files means execution has not started yet
                    result['execution_state'] = 'not_started'
                else:
                    result['execution_state'] = 'running'

        sftp.close()
        ssh.close()

        result['execution_date'] = exec_date

        total = passed + failed
        result.update({
            'passed': passed,
            'failed': failed,
            'total': total,
            'pass_percent': round(passed / total * 100, 1) if total > 0 else 0.0,
            'planned': planned,
        })

    except Exception as exc:
        result['status'] = 'error'
        result['error'] = str(exc)

    return result


def get_dashboard_status_payload(mode):
    """Compute and return status payload used by API and email endpoint."""
    config = load_config()
    servers = config.get('servers', [])
    refresh_interval = config.get('refresh_interval', 30)
    mode = normalize_dashboard_mode(mode)

    if not servers:
        return {
            'servers': [],
            'refresh_interval': refresh_interval,
            'mode': mode,
        }

    results = [None] * len(servers)
    max_workers = min(len(servers), 10)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(check_server, server, mode): i
            for i, server in enumerate(servers)
        }
        for future in as_completed(futures):
            results[futures[future]] = future.result()

    enrich_results_with_bug_info(results)
    return {
        'servers': results,
        'refresh_interval': refresh_interval,
        'mode': mode,
    }


# ---------------------------------------------------------------------------
# Flask routes
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/sit-summary')
def sit_summary():
    return render_template('sit_summary.html')


@app.route('/api/sit-summary')
def api_sit_summary():
    try:
        cycle_count = int(request.args.get('cycles', '1'))
    except ValueError:
        cycle_count = 1
    return jsonify(get_sit_summary_payload(cycle_count))


@app.route('/report/<path:server_name>')
def view_report(server_name):
    """Proxy the HTML report file from a remote server."""
    try:
        config = load_config()
    except Exception as exc:
        return f'Config error: {exc}', 500

    server = next(
        (s for s in config.get('servers', []) if s.get('name') == server_name),
        None
    )
    if not server:
        return 'Server not found', 404

    mode = normalize_dashboard_mode(request.args.get('mode'))
    logs_path = select_logs_path(server, mode)
    if not logs_path:
        return 'No logs path configured for selected dashboard mode', 400

    html_candidates = [
        'Agent-Log-Aggregated.html', 'log.html', 'report.html',
    ]
    try:
        ssh = ssh_connect(server)
        sftp = ssh.open_sftp()
        html_path = None
        for candidate in html_candidates:
            path = f"{logs_path}/{candidate}"
            if remote_file_exists(sftp, path):
                html_path = path
                break
        sftp.close()
        if not html_path:
            ssh.close()
            return 'No HTML report found on server', 404

        # Use gzip on the remote side for fast transfer (HTML compresses ~10x)
        _sin, stdout, _serr = ssh.exec_command(f'gzip -1 -c {html_path}')
        compressed = stdout.read()
        ssh.close()
        return compressed, 200, {
            'Content-Type': 'text/html; charset=utf-8',
            'Content-Encoding': 'gzip',
        }
    except Exception as exc:
        return f'Error fetching report: {exc}', 500


@app.route('/api/status')
def api_status():
    """Return live status for all configured servers."""
    try:
        payload = get_dashboard_status_payload(request.args.get('mode'))
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        return jsonify({'error': f'Config error: {exc}', 'servers': []}), 500
    return jsonify(payload)


@app.route('/api/email-dashboard', methods=['POST'])
def api_email_dashboard():
    """Send dashboard email with latest PNG snapshot attachment."""
    request_body = request.get_json(silent=True) or {}
    view_mode = normalize_dashboard_mode(request_body.get('mode', request.args.get('mode')))

    servers = request_body.get('servers')
    if not isinstance(servers, list) or len(servers) == 0:
        try:
            payload = get_dashboard_status_payload(view_mode)
            servers = payload.get('servers', [])
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            return jsonify({'error': f'Config error: {exc}'}), 500

    try:
        result = send_dashboard_email_with_attachments(servers, view_mode)
    except Exception as exc:
        return jsonify({'error': f'Email send failed: {exc}'}), 500

    if result['sent_count'] == 0:
        return jsonify({
            'ok': False,
            'error': 'SMTP server did not accept email for any recipient',
            **result,
        }), 500

    response = {'ok': result['failed_count'] == 0, **result}
    if result['failed_count'] > 0:
        response['warning'] = 'Some recipients were rejected by SMTP server'
    return jsonify(response)


@app.route('/api/runtime-aggregation-log')
def api_runtime_aggregation_log():
    """Return tail of runtime XML aggregation debug log for troubleshooting."""
    try:
        max_lines = int(request.args.get('lines', '300'))
    except ValueError:
        max_lines = 300
    max_lines = max(20, min(max_lines, 2000))
    return read_runtime_agg_log_tail(max_lines), 200, {
        'Content-Type': 'text/plain; charset=utf-8'
    }


@app.route('/api/config')
def api_config():
    """Return server config without passwords."""
    try:
        config = load_config()
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500

    safe_servers = [
        {k: v for k, v in s.items() if k != 'password'}
        for s in config.get('servers', [])
    ]
    return jsonify({
        'servers': safe_servers,
        'refresh_interval': config.get('refresh_interval', 30),
    })


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    app.run(debug=False, host='0.0.0.0', port=5000)
