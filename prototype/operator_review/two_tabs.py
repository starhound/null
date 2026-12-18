"""Run with the factory_runner directory on PYTHONPATH, playwright-core on NODE_PATH."""
import asyncio
from session_daemon import SessionDaemon
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from server import create_server
from test_factory_fixture import Client, REPO, git, run_worker, short_sha, test_revision_for

HERE = Path(__file__).resolve().parent
assert short_sha('HEAD') == '81cc00599c21300b8281f1a92e2823f109e20a4e', 'Use the pinned API worktree in README.md'
base, code = map(short_sha, ['7d1cd99', '9c8d7cb'])
path = 'prototype/shell_session/test_input_handoff.py'
files = [{'path': path, 'content': git('show', f'{code}:{path}')}]
# Include execution time in stdout so equal code and test pins produce distinct real evidence.
check = {'name': 'scanner_preserves_other_osc', 'cwd': 'prototype/shell_session',
         'argv': [sys.executable, '-c', 'import time, test_input_handoff as t; '
                  't.test_scanner_preserves_other_osc(); print("Passed at ns", time.time_ns())']}


def run(role, name):
    client.create_run('scanner', {'role': role, 'run_id': name})
    proc = run_worker(url, name, 'review-fixture')
    view = client.get_work_order('scanner')
    assert view[role]['status'] == ('passed' if role == 'candidate' else 'failed'), (proc.stdout, proc.stderr)
    return view['evidence_digest']


with tempfile.TemporaryDirectory() as tmp:
    server, _ = create_server(Path(tmp) / 'review.db')
    url = f'http://127.0.0.1:{server.server_port}'
    assets = {
        '/review': ('text/html', (HERE / 'index.html').read_bytes()),
        '/review/panel.js': ('text/javascript', (HERE / 'panel.js').read_bytes()),
        '/review/panel.css': ('text/css', (HERE / 'panel.css').read_bytes()),
    }

    modules = Path(os.environ['NODE_PATH'])
    for name, rel in {
        'htmx.js': 'htmx.org/dist/htmx.min.js', 'xterm.js': '@xterm/xterm/lib/xterm.js',
        'xterm.css': '@xterm/xterm/css/xterm.css', 'fit.js': '@xterm/addon-fit/lib/addon-fit.js',
        'webgl.js': '@xterm/addon-webgl/lib/addon-webgl.js',
    }.items():
        mime = 'text/css' if name.endswith('.css') else 'text/javascript'
        assets['/review/' + name] = (mime, (modules / rel).read_bytes())
    assets['/review/terminal.js'] = ('text/javascript', (HERE / 'terminal.js').read_bytes())
    # Test-only same-origin adapter: expose list and attach, not session creation.
    loop = asyncio.new_event_loop()
    daemon = SessionDaemon(allowed_origin=url)
    threading.Thread(target=loop.run_forever, daemon=True).start()

    async def start_vim():
        return daemon.create_session({'session_id': 'vim', 'label': 'Vim', 'cwd': tmp,
                                      'env': {'TERM': 'xterm-256color'},
                                      'argv': ['vim', '-Z', '-Nu', 'NONE', '-i', 'NONE', '-n', '-X']})

    asyncio.run_coroutine_threadsafe(start_vim(), loop).result(timeout=5)

    async def handoff(sock, head):
        reader = asyncio.StreamReader()
        reader.feed_data(head)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await loop.create_connection(lambda: protocol, sock=sock)
        class MeteredWriter(asyncio.StreamWriter):
            sent = 0

            def write(self, data):
                super().write(data)
                if data[:1] == b'\x82':  # daemon writes one complete binary frame per call
                    self.sent += len(data) - {126: 4, 127: 10}.get(data[1], 2)

        writer = MeteredWriter(transport, protocol, reader, loop)
        await daemon.handle_conn(reader, writer)
        if writer.sent:
            print('Server binary payload bytes at detach:', writer.sent, flush=True)

    class Review(server.RequestHandlerClass):
        def do_GET(self):
            path = self.path.partition('?')[0]
            if path in ('/sessions', '/sessions/vim/pty'):
                self.close_connection = True
                head = self.raw_requestline + str(self.headers).replace('\n', '\r\n').encode('latin1')
                asyncio.run_coroutine_threadsafe(handoff(self.connection.dup(), head), loop).result(90)
                return
            if path not in assets:
                return super().do_GET()
            mime, data = assets[path]
            self.send_response(200)
            self.send_header('Content-Type', mime + '; charset=utf-8')
            self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; "
                             "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

    server.RequestHandlerClass = Review
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = Client(url)
        client.create_work_order({'id': 'scanner', 'repo': str(REPO), 'baseline_sha': base,
                                  'candidate_sha': code, 'test_files': files,
                                  'test_revision': test_revision_for(files), 'required_checks': [check]})
        client.create_work_order({'id': 'failed', 'repo': str(REPO), 'baseline_sha': code,
                                  'candidate_sha': base, 'test_files': files,
                                  'test_revision': test_revision_for(files), 'required_checks': [check]})
        client.create_run('failed', {'role': 'candidate', 'run_id': 'failed-run'})
        run_worker(url, 'failed-run', 'review-fixture')
        assert client.get_work_order('failed')['candidate']['status'] == 'failed'
        run('baseline', 'base')
        first = run('candidate', 'first')
        with subprocess.Popen(['node', str(HERE / 'two_tabs.cjs'), url, first],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as browser:
            try:
                assert browser.stdin is not None and browser.stdout is not None
                assert browser.stdout.readline().strip() == 'ready'
                second = run('candidate', 'second')
                assert second and second != first
                browser.stdin.write(second + '\n')
                browser.stdin.flush()
                assert browser.stdout.readline().strip() == 'approved'
                approved = client.get_work_order('scanner')
                assert [x['evidence_digest'] for x in approved['approval_history']] == [second]
                third = run('candidate', 'third')
                pending = client.get_work_order('scanner')
                assert pending['approval_state'] == 'pending_review' and third != second
                assert pending['approval_history'][0]['superseded_for']['evidence_digest'] == third
                browser.stdin.write(third + '\n')
                browser.stdin.flush()
                assert browser.wait(timeout=40) == 0
            finally:
                if browser.poll() is None:
                    browser.kill()
        result = client.get_work_order('scanner')
        assert result['approval_state'] == 'changes_requested'
        assert result['change_request']['comment'] == 'Review scanner coverage'
        assert result['approval_history'][-1]['supersession_reason'] == 'changes_requested'
        assert client.get_work_order('failed')['change_request']['comment'] == 'Fix the scanner'
        assert [x['evidence_digest'] for x in result['approval_history']] == [second, third]
        assert result['candidate']['run_id'] == 'third'
        print('PASS: stale 409; explicit approval; evidence_changed; replacement approved without rerun')
    finally:
        loop.call_soon_threadsafe(daemon.shutdown)
        loop.call_soon_threadsafe(loop.stop)
        server.shutdown()
        server.server_close()
