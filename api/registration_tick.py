"""The clock for the registration intake.

Vercel calls this every 15 minutes (`crons` in vercel.json) and it asks GitHub
to start `registration-intake.yml` on main. GitHub's own schedule runs hours
late in this repository. Nothing about a registration is read or decided here:
the request carries no input, and the rules stay in tools/auto_merge.py.

Only Vercel's `CRON_SECRET` opens it; without that variable it refuses everyone.
"""
import hmac
import json
import os
from http.server import BaseHTTPRequestHandler

from ssa.forecast_store import GitHubStore

EVENT = 'registration-tick'


def allowed(header):
    secret = os.environ.get('CRON_SECRET', '')
    return len(secret) >= 16 and hmac.compare_digest(
        (header or '').encode(), ('Bearer ' + secret).encode())


def tick(store=None):
    """True when GitHub accepted the request to start the workflow."""
    store = store or GitHubStore()
    answer = store.session.post(store.base + '/dispatches',
                                json={'event_type': EVENT}, timeout=20)
    return answer.status_code == 204


class handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if not allowed(self.headers.get('Authorization')):
            return self.answer(401, 'unauthorized')
        try:
            started = tick()
        except Exception:  # never log it: it may carry credentials
            started = False
        self.answer(200 if started else 503, 'started' if started else 'not_started')

    def answer(self, status, word):
        body = json.dumps({'status': word}).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
