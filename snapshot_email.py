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
    'Nagender.Verma@radisys.com',
    'Aadesh@radisys.com',
    'Ritesh.Kumar@radisys.com',
    'Rahul.Ranjan@radisys.com',
    'Subramani.Govindaraj@radisys.com',
    'Indu.Bala@radisys.com',
    'Arpit.Mishra@radisys.com',
    'Sindhu.Jain@radisys.com',
    'LakshmiPrasanna.Adabala@radisys.com',
    'SaiPrasanth.Davuluri@radisys.com',
    # 'Monika.Sharma@radisys.com',
    # 'Praneet.Gupta@radisys.com',
    # 'Ankita.Gupta@radisys.com',
    # 'Nitin.Gupta@radisys.com',
    # 'bupinder.singh@radisys.com',

]

SNAPSHOT_DIR   = '/root/SRT_Dashboard/snapshots'   # saved on the server
# ──────────────────────────────────────────────────────────────────────────


def now_ist_str(fmt='%d %b %Y  %I:%M %p IST'):
    """Return current time as IST string (server runs UTC, offset +5:30)."""
    utc = datetime.datetime.now(datetime.timezone.utc)
    ist = utc + datetime.timedelta(hours=5, minutes=30)
    return ist.strftime(fmt)


# ── Screenshot ─────────────────────────────────────────────────────────────

def take_screenshot(mode):
    """Return a fresh PNG and status payload for the requested dashboard mode."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 1600, 'height': 900})
        page.add_init_script(
            f"localStorage.setItem('dashboard_view_mode', {json.dumps(mode)})"
        )
        last_exc = None
        for attempt in range(1, 4):
            try:
                # Cache buster ensures each run captures current dashboard state.
                cache_buster = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
                live_url = f'{DASHBOARD_URL}/?snapshot_ts={cache_buster}'
                expected_query = f'mode={mode}'
                with page.expect_response(
                    lambda r: '/api/status' in r.url and expected_query in r.url and r.status == 200,
                    timeout=120000,
                ) as response_info:
                    page.goto(live_url, wait_until='domcontentloaded', timeout=120000)
                page.wait_for_timeout(2000)
                img = page.screenshot(full_page=True)
                data = response_info.value.json()
                browser.close()
                return img, data
            except Exception as exc:
                last_exc = exc
                print(f'Live screenshot attempt {attempt}/3 failed: {exc}')
                page.wait_for_timeout(2000)

        browser.close()
        raise RuntimeError(f'Unable to capture live dashboard screenshot after retries: {last_exc}')


# ── HTML table (used as email body + fallback) ─────────────────────────────

def build_html_table(data, mode_label):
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
    <h3 style="color:#455a64;margin:12px 0 4px">{mode_label}</h3>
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

def _build_msg(to_addr, subject, html_body, snapshots):
    """Build a MIME message addressed to a single recipient."""
    msg = MIMEMultipart('mixed')
    msg['Subject'] = subject
    msg['From']    = FROM_ADDR
    msg['To']      = to_addr

    ts = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d_%H%M')
    alt = MIMEMultipart('alternative')
    msg.attach(alt)
    alt.attach(MIMEText(html_body, 'html', 'utf-8'))

    for mode, screenshot_bytes in snapshots.items():
        screenshot_name = f'srt_dashboard_{mode}_{ts}.png'
        img_attach = MIMEApplication(screenshot_bytes, _subtype='png')
        img_attach.add_header('Content-Disposition', 'attachment', filename=screenshot_name)
        msg.attach(img_attach)

    return msg


def send_email(html_body, snapshots):
    subject = f'SRT Executions Dashboard — Daily Snapshot {now_ist_str()}'

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
        for recipient in TO_ADDRS:
            try:
                msg = _build_msg(recipient, subject, html_body, snapshots)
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
    snapshots = {}
    html_sections = []
    modes = [('runtime', 'Run-time Dashboard'), ('jenkins', 'Last Jenkins Run')]
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)

    for mode, label in modes:
        try:
            print(f'[{ts}] Capturing {label} data and screenshot via playwright ...')
            screenshot, data = take_screenshot(mode)
            snapshots[mode] = screenshot
            fname = now_ist_str(f'srt_dashboard_{mode}_%Y%m%d_%H%M_IST.png')
            fpath = os.path.join(SNAPSHOT_DIR, fname)
            with open(fpath, 'wb') as fh:
                fh.write(screenshot)
            print(f'{label} snapshot saved → {fpath}')
        except Exception as exc:
            print(f'[ERROR] {label} screenshot failed ({exc}). Email will not be sent.')
            return 1

        html_sections.append(build_html_table(data, label))

    html = '<hr style="margin:28px 0">'.join(html_sections)

    print(f'Sending emails via {SMTP_HOST}:{SMTP_PORT} ...')
    send_email(html, snapshots)
    print('Email sent successfully.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
