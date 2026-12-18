"""Chrome integration against an ephemeral product-mode reference daemon."""
import asyncio
from email.parser import BytesParser
from assets import Assets, FILES
import json
import secrets
from pathlib import Path
from urllib.request import Request, urlopen
from session_daemon import AUTH_PRODUCT, SessionDaemon


async def main():
    token = secrets.token_urlsafe(32)
    daemon = SessionDaemon(auth_mode=AUTH_PRODUCT, auth_token=token)
    async def serve(reader, writer):
        # Test adapter only: dispatch exact static routes before the fixture placeholder.
        line = await reader.readline()
        method, target, *_ = line.decode('ascii').split(' ') if line else ('', '')
        path = target.partition('?')[0]
        if method != 'GET' or path not in FILES:
            class Prefixed:
                async def readuntil(self, sep):
                    return line + await reader.readuntil(sep)

                def __getattr__(self, name):
                    return getattr(reader, name)
            return await daemon.handle_conn(Prefixed(), writer)
        raw = await reader.readuntil(b'\r\n\r\n')
        headers = {k.lower(): v for k,v in BytesParser().parsebytes(raw).items()}
        try:
            response, body = assets.get(path, authenticated=daemon._authenticate(headers) is not None)
            writer.write(b'HTTP/1.1 200 OK\r\n')
            for key, value in response.items():
                writer.write(f'{key}: {value}\r\n'.encode('ascii'))
            writer.write(b'Connection: close\r\n\r\n' + body)
        except PermissionError:
            writer.write(b'HTTP/1.1 401 Unauthorized\r\nConnection: close\r\n\r\n')
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, '127.0.0.1', 0, start_serving=False)
    origin = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
    assets = Assets(origin)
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
