"""bikenergy Live. Локальное табло для одного тренерского ноутбука."""
import json
import os
import re
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import receiver
from telemetry import Pool

BASE = Path(__file__).resolve().parent
DEFAULT = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'bikenergy-live' / 'riders.json'
VERSION = '0.4.0'


def check_zone_settings(row, clean):
    """Accept 0.3 profiles without settings. Manual limits are absolute, per rider."""
    lt, maximum = clean['lt'], clean['hrMax']
    if lt is not None and maximum is not None and lt >= maximum:
        raise ValueError('Максимальная ЧСС должна быть выше порога ЧСС.')
    base = row.get('hrBase', 'max' if maximum and not lt else 'lt')
    if base not in ('lt', 'max'):
        raise ValueError('Выбери расчёт от порога или максимума ЧСС.')
    if (lt or maximum) and not (maximum if base == 'max' else lt):
        raise ValueError('Заполни выбранную основу расчёта ЧСС или выбери другую.')
    clean['hrBase'] = base
    for field in ('powerManual', 'hrManual', 'cadenceOff'):
        flag = row.get(field, False)
        if type(flag) is not bool:
            raise ValueError('Неверные параметры профиля.')
        clean[field] = flag
    for kind, length, text in [('power', 5, 'мощности'), ('hr', 6, 'ЧСС')]:
        bounds = row.get(kind + 'Bounds')
        if bounds is None and not clean[kind + 'Manual']:
            clean[kind + 'Bounds'] = None
            continue
        error = 'Проверь границы зон ' + text + '.'
        if not isinstance(bounds, list) or len(bounds) != length:
            raise ValueError(error)
        if kind == 'hr':
            # First value is the start of Z1. Last value may leave Z5 open.
            values = bounds if bounds[-1] is not None else bounds[:-1]
            if any(type(x) is not int or not 1 <= x <= 254 for x in values):
                raise ValueError(error)
            if values[0] > values[1]:
                raise ValueError(error)
            tops = values[1:]
        else:
            tops = bounds
            if any(type(x) is not int or not 0 <= x <= 65534 for x in tops):
                raise ValueError(error)
        if any(a >= b for a, b in zip(tops, tops[1:])):
            raise ValueError(error + ' Верхние границы должны возрастать.')
        clean[kind + 'Bounds'] = list(bounds)


def check_profiles(raw):
    if not isinstance(raw, list) or len(raw) > 16:
        raise ValueError('Можно добавить до 16 профилей.')
    result, owners, ids = [], {}, set()
    for row in raw:
        if not isinstance(row, dict):
            raise ValueError('Неверный формат профиля.')
        uid, name = row.get('id'), row.get('name')
        if not isinstance(uid, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,40}', uid) or uid in ids:
            raise ValueError('Ошибка идентификатора профиля.')
        ids.add(uid)
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 42 or not name.isprintable():
            raise ValueError('Укажи имя длиной от 1 до 42 символов.')
        clean = {'id':uid, 'name':name.strip()}
        for name_field, lower, upper in [('ftp', 1, 1000), ('lt', 40, 240), ('hrMax', 40, 254)]:
            value = row.get(name_field)
            if value is not None and (type(value) is not int or not lower <= value <= upper):
                raise ValueError('Проверь FTP, порог и максимальную ЧСС.')
            clean[name_field] = value
        check_zone_settings(row, clean)
        for field, kinds in [('p', {'11','17'}), ('h', {'120'}), ('c', {'11','17','121','122'})]:
            key = row.get(field, '')
            if not isinstance(key, str):
                raise ValueError('Ошибка номера датчика.')
            if key:
                if (not re.fullmatch(r'[0-9]{2,3}:[0-9]{1,7}', key)
                    or key.split(':')[0] not in kinds or int(key.split(':')[1]) > 1048575):
                    raise ValueError('Проверь выбранный датчик.')
                if key in owners and owners[key] != uid:
                    raise ValueError('Этот датчик уже привязан к другому спортсмену.')
                owners[key] = uid
            clean[field] = key
        if clean['cadenceOff'] and clean['c']:
            raise ValueError('Для отключённого каденса не нужен отдельный датчик.')
        result.append(clean)
    return result


class Console:
    def __init__(self, path=DEFAULT, radio=receiver.scan):
        self.path = path
        self.radio = radio
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.pool = Pool()
        self.bad = 0
        self.since = None
        self.mode = 'idle'
        self.message = 'Приём не запущен'
        self.info = []
        self.revision = 0
        self.riders = []
        self.problem = ''
        try:
            self.riders = check_profiles(json.loads(self.path.read_text(encoding='utf-8')))
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.problem = 'Не удалось прочитать riders.json. Проверь файл перед сохранением.'

    def save(self, riders, rev):
        with self.lock:
            if self.problem:
                raise ValueError(self.problem)
            if rev != self.revision:
                raise ValueError('Профили изменились. Открой форму повторно.')
            riders = check_profiles(riders)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix('.'+secrets.token_hex(5)+'.tmp')
            try:
                tmp.write_text(json.dumps(riders, ensure_ascii=False, indent=2), encoding='utf-8')
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)
            self.riders = riders
            self.revision += 1

    def report(self, mode, msg, info=None):
        with self.lock:
            if self.stop.is_set():
                return
            self.mode, self.message = mode, msg
            if info is not None:
                self.info = list(info)
            if mode == 'live':
                self.since = time.monotonic()
            if mode == 'error':
                self.since = None
                self.pool = Pool()

    def deliver(self, frames, bad):
        now = time.monotonic()
        with self.lock:
            self.bad = bad
            for kind, data in frames:
                self.pool.accept(kind, data, now)

    def worker(self):
        try:
            self.radio(self.stop, self.report, self.deliver)
        except receiver.Cancelled:
            pass
        except receiver.RadioError as exc:
            self.report('error', str(exc))
        except Exception as exc:
            self.report('error', f'Ошибка USB · {type(exc).__name__} · {exc}')
        finally:
            with self.lock:
                if self.stop.is_set():
                    self.mode, self.message = 'idle', 'Приём остановлен'
                    self.pool = Pool()
                    self.since = None
                elif self.mode != 'error':
                    self.report('error', 'Приём завершился. Попробуй снова.')

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return
            self.mode, self.message = 'starting', 'Поиск USB-приёмника…'
            self.stop.clear()
            self.info, self.pool, self.since, self.bad = [], Pool(), None, 0
            self.thread = threading.Thread(target=self.worker, daemon=True)
            self.thread.start()

    def halt(self):
        with self.lock:
            self.stop.set()
            running = self.thread
            self.mode = 'stopping' if running and running.is_alive() else 'idle'
            self.message = 'Завершаю приём…' if self.mode == 'stopping' else 'Приём остановлен'
            self.since, self.pool = None, Pool()
        if running:
            running.join(timeout=2)

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            return dict(version=VERSION, mode=self.mode, message=self.message, details=self.info,
                        sensors=self.pool.snapshot(now) if self.mode=='live' else [], bad=self.bad,
                        missing=self.pool.missing_id, seconds=int(now-self.since) if self.since else 0,
                        riders=self.riders, revision=self.revision, problem=self.problem)


def create_server(console):
    # Веб-интерфейс доступен только с этого компьютера. Из внешней сети входа нет.
    token = secrets.token_hex(24)
    html = (BASE/'Tablo.html').read_text(encoding='utf-8').replace('__SESSION_KEY__', token, 1).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, code=200):
            page = isinstance(body, bytes)
            content = body if page else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', ('text/html' if page else 'application/json')+'; charset=utf-8')
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('X-Frame-Options','DENY')
            self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            try:
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def handle_request(self):
            host = self.server.addr
            path = urlsplit(self.path).path
            if self.headers.get('Host') != host or self.headers.get('Origin', self.server.url) != self.server.url:
                return self.reply({}, 403)
            if path == '/' and self.command == 'GET':
                return self.reply(html)
            if self.headers.get('X-Bikenergy') != token:
                return self.reply({}, 403)
            self.server.ping = time.monotonic()
            if self.command == 'GET' and path == '/api/ping':
                return self.reply({})
            if self.command == 'GET' and path == '/api/state':
                return self.reply(console.snapshot())
            if self.command != 'POST' or self.headers.get_content_type() != 'application/json':
                return self.reply({}, 405)
            try:
                self.connection.settimeout(3)
                length = int(self.headers.get('Content-Length', 0))
                if not 0 <= length <= 50000:
                    raise ValueError('Слишком большой запрос.')
                obj = json.loads(self.rfile.read(length) or b'{}')
                if not isinstance(obj, dict):
                    return self.reply({}, 400)
                if path == '/api/start':
                    console.start()
                elif path == '/api/stop':
                    console.halt()
                elif path == '/api/riders':
                    console.save(obj.get('riders'), obj.get('revision'))
                elif path == '/api/exit':
                    console.halt()
                    self.server.done.set()
                else:
                    return self.reply({}, 404)
            except (OSError, ValueError) as exc:
                return self.reply({'error':str(exc)}, 400)
            self.reply(console.snapshot())

        do_GET = do_POST = handle_request

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.addr = f'127.0.0.1:{server.server_port}'
    server.url = 'http://' + server.addr
    server.timeout = 0.4
    server.ping = time.monotonic()
    server.done = threading.Event()
    return server


def main():
    console = Console()
    with create_server(console) as server:
        print(f'\nbikenergy LIVE  {VERSION}\n{server.url}/\n', flush=True)
        print('Оставь это окно открытым, пока работает табло. Для выхода нажми Ctrl+C.')
        if '--no-browser' not in sys.argv:
            threading.Timer(0.4, webbrowser.open, args=(server.url+'/',)).start()
        try:
            # Даём время закрытой по ошибке вкладке вернуться. Не оставляем приёмник занятым.
            while not server.done.is_set() and time.monotonic()-server.ping < 150:
                server.handle_request()
        except KeyboardInterrupt:
            pass
        finally:
            console.halt()


if __name__ == '__main__':
    main()
