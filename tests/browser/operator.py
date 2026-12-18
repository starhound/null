"""Chrome integration against an ephemeral product-mode daemon."""
import asyncio
import tempfile
from null.ui import Assets
import json
import secrets
from pathlib import Path
from urllib.request import Request, urlopen
from null.daemon.session_daemon import AUTH_PRODUCT, SessionDaemon


async def main(workdir):
    token = secrets.token_urlsafe(32)
    daemon = SessionDaemon(auth_mode=AUTH_PRODUCT, auth_token=token)
    server = await asyncio.start_server(daemon.handle_conn, '127.0.0.1', 0, start_serving=False)
    origin = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
    daemon.assets = Assets(origin)
    daemon.allowed_origin = origin
    async with server:
        await server.start_serving()
        def mint():
            req = Request(origin + '/auth/bootstrap-code', method='POST',
                          headers={'Authorization': 'Bearer ' + token})
            with urlopen(req, timeout=5) as response:
                return json.load(response)['code']
        code = await asyncio.to_thread(mint)
        daemon.create_session({'session_id': 'vim', 'label': 'Vim', 'cwd': workdir,
                               'argv': ['vim', '-Z', '-Nu', 'NONE', '-i', 'NONE', '-n', '-X'],
                               'env': {'TERM': 'xterm-256color'}})
        browser = await asyncio.create_subprocess_exec(
            'node', str(Path(__file__).with_name('operator.cjs')), origin,
            stdin=asyncio.subprocess.PIPE)
        try:
            await asyncio.wait_for(browser.communicate(code.encode()), timeout=60)
        finally:
            if browser.returncode is None:
                browser.kill()
                await browser.wait()
            daemon.shutdown()
        if browser.returncode:
            raise SystemExit(browser.returncode)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(main(tmp))