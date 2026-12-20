"""Разбор сообщений ANT и показаний велодатчиков. Для разбора записей USB не нужен."""
from collections import deque
from functools import reduce
from operator import xor

TYPES = {11: 'PWR', 17: 'FE-C', 120: 'HR', 121: 'S+C', 122: 'CAD'}
STALE = 5.0     # Сколько ждать свежего значения, прежде чем показать прочерк.
COAST = 3.5     # Задержка при повторе старого события педалирования.


def frame(command, data):
    """Структура кадра USB ANT. Контрольный байт даёт XOR всего кадра, равный нулю."""
    head = bytes((0xA4, len(data), command)) + bytes(data)
    return head + bytes((reduce(xor, head),))


class Frames:
    """Один пакет USB может содержать несколько кадров или часть кадра."""
    def __init__(self):
        self.buf = bytearray()
        self.bad = 0

    def push(self, chunk):
        self.buf.extend(chunk)
        result = []
        while self.buf:
            pos = self.buf.find(0xA4)
            if pos < 0:
                self.buf.clear()
                break
            del self.buf[:pos]
            if len(self.buf) < 4:
                break
            length = self.buf[1] + 4
            if length > 68:
                del self.buf[0]
                self.bad += 1
                continue
            if len(self.buf) < length:
                break
            if reduce(xor, self.buf[:length]):
                del self.buf[0]
                self.bad += 1
                continue
            result.append((self.buf[2], bytes(self.buf[3:length-1])))
            del self.buf[:length]
        return result


def word(data, i):
    return data[i] + (data[i+1] << 8)


def unpack(command, payload):
    """Выделяем профиль и 20-битный номер. Без номера привязка небезопасна."""
    if command == 0x4E and len(payload) >= 14 and payload[9] & 0x80:
        page, ident = payload[1:9], payload[10:14]
    elif command == 0x5D and len(payload) >= 13:
        ident, page = payload[1:5], payload[5:13]
    else:
        return None
    code = ident[2] & 0x7F
    if code not in TYPES:
        return None
    num = word(ident, 0) | ((ident[3] & 0xF0) << 12)
    return code, num, page


class Source:
    """Измерения одного профиля. Для мощности и каденса важна отдельная свежесть."""
    def __init__(self, code, number):
        self.code, self.number = code, number
        self.key = f'{code}:{number}'
        self.last = None
        self.values = {}
        self.watts = deque(maxlen=96)
        self.packets = 0
        self.crank = None
        self.event = None
        self.torque = None

    def put(self, metric, value, now):
        if value is None:
            self.values.pop(metric, None)
            if metric == 'w':
                self.watts.clear()
            return
        self.values[metric] = (now, value)
        if metric == 'w':
            self.watts.append((now, value))

    def rpm_page(self, page, now):
        # Датчик каденса и комбинированный датчик размещают поля по-разному.
        i = 0 if self.code == 121 else 4
        ticks, count = word(page, i), word(page, i+2)
        prev = self.crank
        if prev is None or now - prev[2] > 40:
            self.crank = (ticks, count, now)
            return
        elapsed, turns = (ticks-prev[0]) % 65536, (count-prev[1]) % 65536
        if turns and elapsed:
            rpm = round(60 * 1024 * turns / elapsed)
            self.put('c', rpm if 0 < rpm <= 254 else None, now)
            self.crank = (ticks, count, now)
        elif now - prev[2] >= COAST:
            self.put('c', 0, now)

    def power_page(self, page, now):
        # Стандартная страница мощности и профиль тренажёра FE-C.
        if self.code == 17:
            watts, cadence = word(page, 5) & 0xFFF, page[2]
            if watts == 0xFFF:
                watts = None
        else:
            watts, cadence = word(page, 6), page[3]
            if watts == 0xFFFF:
                watts = None
        if cadence == 255:
            cadence = None
        stamp = (page[1], watts, cadence)
        if self.event is None or self.event[0] != stamp:
            self.event = (stamp, now)
        elif now - self.event[1] >= COAST:
            # Некоторые педали после остановки повторяют последнюю страницу.
            if watts is not None:
                watts = 0
            if cadence is not None:
                cadence = 0
        self.put('w', watts, now)
        self.put('c', cadence, now)

    def torque_page(self, page, now):
        # Ряд измерителей передаёт момент на колесе (17) или шатуне (18).
        # Если есть недавняя обычная страница, для ватт она приоритетна.
        prev = self.torque
        clock, torque = word(page, 4), word(page, 6)
        if prev is None or page[0] != prev[0] or now-prev[3] > 20:
            self.torque = (page[0], clock, torque, now)
            return
        delta = (clock - prev[1]) % 65536
        if delta:
            self.torque = (page[0], clock, torque, now)
        if self.event and now-self.event[1] < 2.5:
            return
        if delta:
            # Момент в 1/32 Н·м, период в 1/2048 с.
            value = round(2 * 3.14159265 * 64 * ((torque-prev[2]) % 65536) / delta)
            if value <= 4000:
                self.put('w', value, now)
            self.put('c', page[3] if page[3] < 255 else None, now)
        elif now-prev[3] >= COAST:
            self.put('w', 0, now)
            if page[3] != 255:
                self.put('c', 0, now)

    def update(self, page, now):
        if len(page) != 8:
            return
        if self.last is not None and now-self.last >= STALE:
            self.event = self.crank = self.torque = None
            self.watts.clear()
            self.values.clear()
        self.last = now
        self.packets += 1
        if self.code == 120:
            if (page[0] & 127) <= 7:
                self.put('h', page[7] if 0 < page[7] < 255 else None, now)
        elif self.code in (121, 122):
            if self.code == 121 or (page[0] & 127) <= 7:
                self.rpm_page(page, now)
        elif (self.code == 11 and page[0] == 16) or (self.code == 17 and page[0] == 25):
            self.power_page(page, now)
        elif self.code == 11 and page[0] in (17, 18):
            self.torque_page(page, now)

    def snapshot(self, now):
        age = now-self.last
        data = dict(key=self.key, kind=TYPES[self.code], number=self.number,
                    age=round(age, 1), packets=self.packets, alive=age < STALE,
                    w=None, c=None, h=None, avg=None)
        for field, (when, value) in self.values.items():
            if now-when < STALE:
                data[field] = value
        window = [v for t,v in self.watts if now - t < 3.0]
        if data['w'] is not None and window:
            data['avg'] = round(sum(window)/len(window))
        return data


class Pool:
    def __init__(self):
        self.sources = {}
        self.missing_id = 0

    def accept(self, cmd, data, now):
        if cmd == 0x4E and (len(data) < 14 or not data[9] & 0x80):
            self.missing_id += 1
        part = unpack(cmd, data)
        if part is None:
            return
        code, num, page = part
        if (code, num) not in self.sources:
            self.sources[(code, num)] = Source(code, num)
        self.sources[(code, num)].update(page, now)

    def snapshot(self, now):
        return [s.snapshot(now) for s in self.sources.values() if now - s.last <= 90]
