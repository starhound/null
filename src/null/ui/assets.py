"""Build once with npm ci --ignore-scripts && python assets.py. Runtime: stdlib only."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
import json
import re

HERE = Path(__file__).resolve().parent
BUNDLE = HERE / 'operator.zip'
PUBLIC = frozenset(('/launch', '/launch.js'))
FILES = {
    '/launch': 'launch.html', '/launch.js': 'launch.js', '/review': 'index.html',
    '/review/panel.js': 'panel.js', '/review/terminal.js': 'terminal.js',
    '/review/panel.css': 'panel.css', '/review/tokens.css': 'tokens.css',
    '/review/htmx.js': 'node_modules/htmx.org/dist/htmx.min.js',
    '/review/xterm.js': 'node_modules/@xterm/xterm/lib/xterm.js',
    '/review/xterm.css': 'node_modules/@xterm/xterm/css/xterm.css',
    '/review/fit.js': 'node_modules/@xterm/addon-fit/lib/addon-fit.js',
    '/review/webgl.js': 'node_modules/@xterm/addon-webgl/lib/addon-webgl.js',
}


def build(output=BUNDLE):
    files = {route[1:]: HERE / path for route, path in FILES.items()}
    for name, version in json.loads((HERE / 'package.json').read_text())['dependencies'].items():
        package = HERE / 'node_modules' / name
        if json.loads((package / 'package.json').read_text())['version'] != version:
            raise ValueError(f'Unexpected version: {name}')
        files[f'licenses/{name}/LICENSE'] = package / 'LICENSE'
    with ZipFile(output, 'w') as archive:
        for name, source in sorted(files.items()):
            archive.writestr(ZipInfo('static/' + name if name != 'review' else 'static/index.html'),
                             source.read_bytes(), compress_type=ZIP_DEFLATED)


class Assets:
    """Mount exact GET paths. Inject the configured origin, never the request Host."""
    def __init__(self, origin, bundle=BUNDLE):
        match = re.fullmatch(r'(https?)://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(:[0-9]{1,5})?', origin)
        if not match:
            raise ValueError('Expected a configured HTTP(S) origin without a path')
        port = match.group(3)
        if port is not None and not 1 <= int(port[1:]) <= 65535:
            raise ValueError('Origin port must be between 1 and 65535')
        ws = 'ws' + origin[4:]
        self.csp = ("default-src 'none'; script-src 'self'; style-src 'self'; "
                    "img-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
                    "frame-ancestors 'none'; form-action 'none'; connect-src 'self' " + ws)
        with ZipFile(bundle) as archive:
            self.data = {route: archive.read('static/index.html' if route == '/review' else 'static' + route)
                         for route in FILES}

    def get(self, path, *, authenticated):
        if path not in self.data:
            return None  # Leave API paths such as /review/queue to the daemon.
        if path not in PUBLIC and not authenticated:
            raise PermissionError('Operator session required')
        data = self.data[path]
        mime = {'.js': 'text/javascript', '.css': 'text/css'}.get(Path(path).suffix, 'text/html')
        return {'Content-Type': mime + '; charset=utf-8', 'Content-Length': str(len(data)),
                'Content-Security-Policy': self.csp, 'Referrer-Policy': 'no-referrer',
                'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                'Cross-Origin-Resource-Policy': 'same-origin'}, data


if __name__ == '__main__':
    build()
