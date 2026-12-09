#!/usr/bin/env python3
"""GitHub webhook receiver for Matrimony auto-deploy.

Runs on the Incus host. Validates the GitHub HMAC signature against the secret
in /opt/matrimony-hook/.webhook-secret. Deploys a freshly built image in the
background on either trigger:
- `workflow_run` success of the Image workflow on main, or
- a `push` to main (polls until the refreshed image digest changes, since the
  workflow needs a few minutes to publish).
Deploy = refresh the local image copy, `incus rebuild` the container, start it.

Run as a systemd service (matrimony-hook.service).
"""
import hashlib
import hmac
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRET_FILE = '/opt/matrimony-hook/.webhook-secret'
PORT = 8394
LOG = '/var/log/matrimony-hook.log'
REMOTE_IMAGE = 'ghcr-auth:communitypokeorg/matrimony'
LOCAL_ALIAS = 'matrimony'
INSTANCE = 'matrimony-v2'


def log(msg):
    with open(LOG, 'a') as f:
        f.write(msg + '\n')


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL)
    log('[hook] $ {}\n{}{}'.format(' '.join(cmd), r.stdout[-2000:], r.stderr[-2000:]))
    return r.returncode


def local_digest():
    r = subprocess.run(['incus', 'image', 'info', LOCAL_ALIAS],
                       capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    return r.stdout or ''


def update_bot_when_ready():
    """push event fired: the Image workflow needs a few minutes to publish.
    Poll the local image copy until `incus image copy --refresh` reports a new
    image, then redeploy. Gives up after ~20 minutes."""
    import time
    before = local_digest()
    for _ in range(40):
        time.sleep(30)
        rc = subprocess.run(['incus', 'image', 'copy', REMOTE_IMAGE, 'local:', '--refresh', '--alias', LOCAL_ALIAS],
                            capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
        now = local_digest()
        if rc.returncode == 0 and now != before:
            log('[hook] new image detected after push, redeploying')
            redeploy()
            return
    log('[hook] gave up waiting for a new image after push')


def redeploy():
    try:
        if run(['incus', 'rebuild', '-f', LOCAL_ALIAS, INSTANCE]) != 0:
            log('[hook] rebuild FAILED, aborting')
            return
        rc = run(['incus', 'start', INSTANCE])
        log('[hook] deploy {}'.format('done' if rc == 0 else f'START FAILED rc={rc}'))
    except Exception as e:
        log(f'[hook] deploy error: {e!r}')


def update_bot():
    try:
        log('[hook] starting deploy')
        if run(['incus', 'image', 'copy', REMOTE_IMAGE, 'local:', '--refresh', '--alias', LOCAL_ALIAS]) != 0:
            log('[hook] image refresh FAILED, aborting')
            return
        if run(['incus', 'rebuild', '-f', LOCAL_ALIAS, INSTANCE]) != 0:
            log('[hook] rebuild FAILED, aborting')
            return
        rc = run(['incus', 'start', INSTANCE])
        log('[hook] deploy {}'.format('done' if rc == 0 else f'START FAILED rc={rc}'))
    except Exception as e:
        log(f'[hook] deploy error: {e!r}')


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b'ok\n'
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length) if length else b''
        sig = self.headers.get('X-Hub-Signature-256', '')
        try:
            with open(SECRET_FILE, 'rb') as f:
                secret = f.read().strip()
        except OSError:
            secret = b''
        mac = hmac.new(secret, body, hashlib.sha256)
        expected = 'sha256=' + mac.hexdigest()
        if not secret or not sig or not hmac.compare_digest(expected, sig):
            log('[hook] BAD signature from {}'.format(self.headers.get('X-Forwarded-For', self.client_address[0])))
            self.send_response(403)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        event = self.headers.get('X-GitHub-Event', '')
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {}
        log(f'[hook] event={event}')
        if event == 'push' and payload.get('ref') == 'refs/heads/main':
            threading.Thread(target=update_bot_when_ready, daemon=True).start()
        elif event == 'workflow_run':
            wr = payload.get('workflow_run') or {}
            if (payload.get('action') == 'completed'
                    and wr.get('conclusion') == 'success'
                    and wr.get('head_branch') == 'main'
                    and 'image' in (wr.get('name') or '').lower()):
                threading.Thread(target=update_bot, daemon=True).start()
        out = b'accepted\n'
        self.send_response(202)
        self.send_header('Content-Type', 'text/plain')
        self.send_header('Content-Length', str(len(out)))
        self.end_headers()
        self.wfile.write(out)


if __name__ == '__main__':
    log(f'[hook] listening on 0.0.0.0:{PORT}')
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
