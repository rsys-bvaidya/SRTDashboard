#!/usr/bin/env python3
"""
snapshot_email.py
-----------------
Takes a full-page screenshot of the SRT Dashboard and emails it to the
configured recipient.  If playwright / Chromium is not available it falls
back to an HTML status table built from the /api/status endpoint.

Run directly for a quick test:
    /root/SRT_Dashboard/venv/bin/python3 /root/SRT_Dashboard/snapshot_email.py

Scheduled via cron (see setup_snapshot.py).
"""

import json
import os
import sys
import smtplib
import datetime
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication

# ── Configuration ──────────────────────────────────────────────────────────
DASHBOARD_URL  = 'http://localhost:5000'
API_URL        = 'http://localhost:5000/api/status'

SMTP_HOST      = 'mail.radisys.com'
SMTP_PORT      = 25
FROM_ADDR      = 'donotreply@radisys.com'
TO_ADDRS       = [
    'Bharti.Vaidya@radisys.com',
   # 'Nagender.Verma@radisys.com',
   # 'Aadesh@radisys.com',
#    'Monika.Sharma@radisys.com',
#    'Praneet.Gupta@radisys.com',
#    'Ankita.Gupta@radisys.com',
#    'Nitin.Gupta@radisys.com',
#    'bupinder.singh@radisys.com',
#    'Ritesh.Kumar@radisys.com',
 #   'Rahul.Ranjan@radisys.com',
  #  'Subramani.Govindaraj@radisys.com',
   # 'Indu.Bala@radisys.com',
   # 'Arpit.Mishra@radisys.com',
   # 'Sindhu.Jain@radisys.com'
]

SNAPSHOT_DIR   = '/root/SRT_Dashboard/snapshots'   # saved on the server
# ──────────────────────────────────────────────────────────────────────────


def now_ist_str(fmt='%d %b %Y  %I:%M %p IST'):
    """Return current time as IST string (server runs UTC, offset +5:30)."""
    utc = datetime.datetime.now(datetime.timezone.utc)
    ist = utc + datetime.timedelta(hours=5, minutes=30)
    return ist.strftime(fmt)


# ── Screenshot ─────────────────────────────────────────────────────────────

def take_screenshot():
    """Return a fresh PNG bytes snapshot of the live dashboard page."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 1600, 'height': 900})
        last_exc = None
        for attempt in range(1, 4):
            try:
                # Cache buster ensures each run captures current dashboard state.
                cache_buster = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
                live_url = f'{DASHBOARD_URL}/?snapshot_ts={cache_buster}'
                with page.expect_response(lambda r: '/api/status' in r.url and r.status == 200, timeout=45000):
                    page.goto(live_url, wait_until='domcontentloaded', timeout=45000)
                page.wait_for_timeout(2000)
                img = page.screenshot(full_page=True)
                browser.close()
                return img
            except Exception as exc:
                last_exc = exc
                print(f'Live screenshot attempt {attempt}/3 failed: {exc}')
                page.wait_for_timeout(2000)

        browser.close()
        raise RuntimeError(f'Unable to capture live dashboard screenshot after retries: {last_exc}')


# ── HTML table (used as email body + fallback) ─────────────────────────────

def build_html_table(data):
    rows = ''
    for s in data.get('servers', []):
        state  = s.get('execution_state', 'unknown')
        status = s.get('status', 'ok')
        passed = s.get('passed', 0)
        failed = s.get('failed', 0)
        total  = s.get('total', 0)
        pct    = s.get('pass_percent', 0.0)
        error  = s.get('error') or '—'

        if status == 'error':
            bg    = '#fff3cd'
            badge = '<span style="color:#856404">&#9888; UNREACHABLE</span>'
        elif state == 'completed':
            bg    = '#d4edda' if failed == 0 else '#f8d7da'
            badge = '<span style="color:#155724">&#10003; COMPLETED</span>'
        elif state == 'running':
            bg    = '#cce5ff'
            badge = '<span style="color:#004085">&#9654; RUNNING</span>'
        elif state == 'not_started':
            bg    = '#fff8e1'
            badge = '<span style="color:#856404">&#9203; NOT STARTED</span>'
        else:
            bg    = '#e2e3e5'
            badge = '<span style="color:#383d41">UNKNOWN</span>'

        rows += f"""
        <tr style="background:{bg}">
          <td style="padding:8px 12px;border:1px solid #dee2e6;font-weight:600">{s['name']}</td>
          <td style="padding:8px 12px;border:1px solid #dee2e6;text-align:center">{badge}</td>
          <td style="padding:8px 12px;border:1px solid #dee2e6;text-align:center;color:#155724;font-weight:700">{passed}</td>
          <td style="padding:8px 12px;border:1px solid #dee2e6;text-align:center;color:#721c24;font-weight:700">{failed}</td>
          <td style="padding:8px 12px;border:1px solid #dee2e6;text-align:center">{total}</td>
          <td style="padding:8px 12px;border:1px solid #dee2e6;text-align:center">{pct}%</td>
          <td style="padding:8px 12px;border:1px solid #dee2e6;font-size:12px;color:#666">{error}</td>
        </tr>"""

    return f"""\
<html>
<body style="font-family:Arial,sans-serif;margin:24px">
  <h2 style="color:#2c3e50;margin-bottom:4px">SRT Executions Dashboard — Daily Snapshot</h2>
  <p style="color:#666;margin-top:4px">
    Captured: <b>{now_ist_str()}</b> &nbsp;|&nbsp;
    <a href="{DASHBOARD_URL}">Open Live Dashboard</a>
  </p>
  <table style="border-collapse:collapse;width:100%;font-size:14px;margin-top:12px">
    <thead>
      <tr style="background:#343a40;color:white">
        <th style="padding:10px 12px;border:1px solid #454d55;text-align:left">Test Suite</th>
        <th style="padding:10px 12px;border:1px solid #454d55">State</th>
        <th style="padding:10px 12px;border:1px solid #454d55">Passed</th>
        <th style="padding:10px 12px;border:1px solid #454d55">Failed</th>
        <th style="padding:10px 12px;border:1px solid #454d55">Total</th>
        <th style="padding:10px 12px;border:1px solid #454d55">Pass %</th>
        <th style="padding:10px 12px;border:1px solid #454d55;text-align:left">Notes</th>
      </tr>
    </thead>
    <tbody>{rows}</tbody>
  </table>
  <p style="color:#999;font-size:11px;margin-top:16px">
    Automated snapshot — SRT Dashboard @ {DASHBOARD_URL}
  </p>
</body>
</html>"""


# ── Email sender ───────────────────────────────────────────────────────────

def _build_msg(to_addr, subject, html_body, screenshot_bytes):
    """Build a MIME message addressed to a single recipient."""
    msg = MIMEMultipart('mixed')
    msg['Subject'] = subject
    msg['From']    = FROM_ADDR
    msg['To']      = to_addr

    ts = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d_%H%M')
    screenshot_name = f'srt_dashboard_{ts}.png'

    alt = MIMEMultipart('alternative')
    msg.attach(alt)
    alt.attach(MIMEText(html_body, 'html', 'utf-8'))

    if screenshot_bytes:
        # Keep a single attachment: latest dashboard PNG only.
        img_attach = MIMEApplication(screenshot_bytes, _subtype='png')
        img_attach.add_header('Content-Disposition', 'attachment', filename=screenshot_name)
        msg.attach(img_attach)

    return msg


def send_email(html_body, screenshot_bytes=None):
    subject = f'SRT Dashboard Snapshot {now_ist_str()}'

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
        for recipient in TO_ADDRS:
            try:
                msg = _build_msg(recipient, subject, html_body, screenshot_bytes)
                refused = smtp.sendmail(FROM_ADDR, [recipient], msg.as_string())
                if refused:
                    print(f'  [WARN] {recipient} refused by server: {refused}')
                else:
                    print(f'  ✓  Sent to {recipient}')
            except Exception as exc:
                print(f'  [ERROR] Failed to send to {recipient}: {exc}')


# ── Main ───────────────────────────────────────────────────────────────────

def main():
    ts = now_ist_str('%Y-%m-%d %H:%M IST')
    print(f'[{ts}] Fetching API status ...')
    try:
        with urllib.request.urlopen(API_URL, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except Exception as exc:
        # Keep email flow alive even if dashboard API is temporarily unreachable.
        print(f'API fetch failed ({exc}) — using fallback empty status table.')
        data = {'servers': []}

    screenshot = None
    try:
        print('Taking screenshot via playwright ...')
        screenshot = take_screenshot()
        print(f'Screenshot ready ({len(screenshot):,} bytes).')
    except Exception as exc:
        print(f'[ERROR] Live screenshot failed ({exc}). Email will not be sent to avoid stale attachment.')
        return 1

    # Save screenshot to disk with IST timestamp in filename
    if screenshot:
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        fname = now_ist_str('srt_dashboard_%Y%m%d_%H%M_IST.png')
        fpath = os.path.join(SNAPSHOT_DIR, fname)
        with open(fpath, 'wb') as fh:
            fh.write(screenshot)
        print(f'Snapshot saved → {fpath}')

    html = build_html_table(data)

    print(f'Sending emails via {SMTP_HOST}:{SMTP_PORT} ...')
    send_email(html, screenshot)
    print('Email sent successfully.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
