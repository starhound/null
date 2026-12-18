"""Chrome integration against an ephemeral product-mode reference daemon."""
import asyncio
import json
import secrets
from pathlib import Path
from urllib.request import Request, urlopen
from session_daemon import AUTH_PRODUCT, SessionDaemon


async def main():
    token = secrets.token_urlsafe(32)
    daemon = SessionDaemon(auth_mode=AUTH_PRODUCT, auth_token=token)
    server = await asyncio.start_server(daemon.handle_conn, '127.0.0.1', 0, start_serving=False)
    origin = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
    daemon.allowed_origin = origin
    async with server:
        await server.start_serving()
        def mint():
            req = Request(origin + '/auth/bootstrap-code', method='POST',
                          headers={'Authorization': 'Bearer ' + token})
            with urlopen(req, timeout=5) as response:
                return json.load(response)['code']
        code = await asyncio.to_thread(mint)
        browser = await asyncio.create_subprocess_exec(
            'node', str(Path(__file__).with_name('launch_gate.cjs')), origin,
            stdin=asyncio.subprocess.PIPE)
        await browser.communicate(code.encode())
        if browser.returncode:
            raise SystemExit(browser.returncode)


if __name__ == '__main__':
    asyncio.run(main())
