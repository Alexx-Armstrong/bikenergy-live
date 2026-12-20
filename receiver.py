"""Только приём ANT+. Записываем команды настройки в USB-приёмник.
Программа не запрашивает страницы у станка и не посылает по радио команды сопротивления.
"""
from pathlib import Path
from contextlib import suppress
from time import monotonic
import os
import sys
import errno
import logging
import struct

from telemetry import Frames, frame

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE/'vendor'/'pyusb-1.3.1-py3-none-any.whl'))
sys.path.insert(1, str(HERE/'optional'))
USB_IDS = {(0x0fcf, 0x1008): 'ANT USB2', (0x0fcf, 0x1009): 'ANT USB-m'}
# Параметры стандартной открытой спортивной сети ANT+ (совместимы с OpenANT).
SPORT_NETWORK = bytes.fromhex("B9 A5 21 FB BD 72 C3 45")
FREQUENCY = 57
ACTIVATION = {
    0x46: 'сеть ANT+', 0x42: 'канал приёма', 0x51: 'фильтр датчиков',
    0x66: 'номера датчиков', 0x6E: 'расширенные сообщения',
    0x45: 'частота', 0x5B: 'непрерывный приём'
}


class RadioError(Exception):
    pass


class Cancelled(Exception):
    pass


def windows_drivers():
    """Только подключённые USB-устройства ANT. Не запрашиваем серийники и личные данные."""
    if sys.platform != 'win32':
        return []
    import ctypes as ct
    from ctypes import wintypes as wt
    import re
    import winreg
    api = ct.WinDLL('cfgmgr32.dll')
    size = wt.ULONG()
    flag = 0x100 | 0x1  # PRESENT | ENUMERATOR
    result = []
    try:
        if api.CM_Get_Device_ID_List_SizeW(ct.byref(size), 'USB', flag):
            return result
        chars = ct.create_unicode_buffer(size.value + 1)
        if api.CM_Get_Device_ID_ListW('USB', chars, size.value, flag):
            return result
        for did in chars[:].split('\0'):
            match = re.match(r'USB\\VID_([0-9A-F]{4})&PID_([0-9A-F]{4})', did.upper())
            if not match:
                continue
            label, service = '', ''
            with suppress(OSError):
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                    'SYSTEM\\CurrentControlSet\\Enum\\' + did) as dev:
                    with suppress(OSError):
                        label = str(winreg.QueryValueEx(dev,'DeviceDesc')[0]).split(';')[-1]
                    with suppress(OSError):
                        service = str(winreg.QueryValueEx(dev,'Service')[0])
            if match[1] == '0FCF' or re.search(r'\bANT(\+|USB|\b)', label, re.I):
                result.append(f'{match[1]}:{match[2]}  ·  {service or "драйвер не определён"}')
    except (OSError, ValueError, AttributeError):
        pass
    return result


def backends():
    import usb.backend.libusb0 as legacy
    import usb.backend.libusb1 as modern
    logging.getLogger('usb.libloader').setLevel(logging.CRITICAL)
    if sys.platform == 'win32':
        # Драйвер Dynastream, уже используемый многими тренировочными программами.
        # Используем системный путь, не загружаем случайные одноимённые DLL из PATH.
        system = Path(os.environ.get('SystemRoot', r'C:\Windows'))/'System32'
        dll = system/'libusb0.dll'
        if dll.is_file():
            yield 'libusb0', legacy.get_backend(find_library=lambda _: str(dll))
        try:
            import libusb_package
        except ImportError:
            pass
        else:
            yield 'libusb1', libusb_package.get_libusb1_backend()
        dll2 = system/'libusb-1.0.dll'
        if dll2.is_file():
            yield 'libusb1', modern.get_backend(find_library=lambda _: str(dll2))
    else:
        yield 'libusb1', modern.get_backend()


class Transport:
    def __init__(self, dev, name):
        import usb.util
        import usb.core
        self.dev = dev
        self.usb = usb
        # Задаём конфигурацию один раз. Не читаем серийный номер у клонов USB2.
        try:
            dev.set_configuration()
        except usb.core.USBError:
            if dev.get_active_configuration().bConfigurationValue != 1:
                raise
        intf = dev.get_active_configuration()[(0, 0)]
        usb.util.claim_interface(dev, intf)
        endpoints = [ep for ep in intf if ep.bmAttributes & 3 in (2, 3)]
        self.incoming = next(ep for ep in endpoints if ep.bEndpointAddress & 128)
        self.outgoing = next(ep for ep in endpoints if not ep.bEndpointAddress & 128)
        self.block = max(64, self.incoming.wMaxPacketSize)
        self.label = f'{USB_IDS[(dev.idVendor, dev.idProduct)]} · 0FCF:{dev.idProduct:04X} · {name}'

    def send(self, cmd, data):
        if cmd not in ACTIVATION and cmd != 0x4A:
            raise ValueError('Эта команда в режиме приёма не разрешена')
        packet = frame(cmd, data)
        if self.outgoing.write(packet, timeout=900) != len(packet):
            raise RadioError('USB-приёмник принял неполную команду.')

    def read(self):
        try:
            return bytes(self.incoming.read(self.block, timeout=150))
        except self.usb.core.USBTimeoutError:
            return b''
        except self.usb.core.USBError as exc:
            # libusb-win32 иногда возвращает таймаут как обычную USBError.
            if (exc.errno in (60, 110, errno.ETIMEDOUT, 10060)
                    or getattr(exc, 'backend_error_code', None) in (-7, -116, -110)
                    or 'timed out' in str(exc).lower() or 'timeout' in str(exc).lower()):
                return b''
            raise

    def close(self):
        with suppress(Exception):
            self.send(0x4A, [0])  # Возвращаем только наш приёмник в исходный режим.
        with suppress(Exception):
            self.usb.util.dispose_resources(self.dev)


class Radio:
    """Канал 0 с любым номером и типом датчика. Ждём подтверждение каждой команды."""
    def __init__(self, wire, stop):
        self.wire, self.stop = wire, stop
        self.decoder = Frames()

    def receive(self):
        if self.stop.is_set():
            raise Cancelled()
        return self.decoder.push(self.wire.read())

    def command(self, cmd, data):
        self.wire.send(cmd, data)
        end = monotonic() + 1.6
        while monotonic() < end:
            for kind, msg in self.receive():
                if kind == 0x40 and len(msg) >= 3 and msg[1] == cmd:
                    if msg[2]:
                        raise RadioError(f'Приёмник отклонил настройку «{ACTIVATION[cmd]}» (0x{msg[2]:02X}).')
                    return
        raise RadioError(f'Нет ответа на команду «{ACTIVATION[cmd]}» (0x{cmd:02X}).')

    def start(self):
        self.wire.send(0x4A, [0])
        if self.stop.wait(0.55):
            raise Cancelled()
        self.command(0x46, bytes([0]) + SPORT_NETWORK)
        self.command(0x42, [0, 0, 0])
        self.command(0x51, [0, 0, 0, 0, 0])
        try:
            self.command(0x66, [0, 1])
        except RadioError:
            self.command(0x6E, [0, 0x80])
        self.command(0x45, [0, FREQUENCY])
        try:
            self.command(0x5B, [0, 1])
        except RadioError:
            self.command(0x5B, [0])

    def run(self, deliver):
        while not self.stop.is_set():
            batch = self.receive()
            if batch:
                if any(tag == 0x6F for tag, _ in batch):
                    raise RadioError('Приёмник перезапустился. Запусти приём снова.')
                deliver(batch, self.decoder.bad)


def scan(stop, report, deliver):
    """Ищем USB2 и USB-m. Работа прекращается сразу после выбора одного приёмника."""
    import usb.core
    import usb.util
    details = windows_drivers()
    report('starting', 'Проверяю USB-приёмник…', details)
    found, usable = False, False
    reason = ''
    for name, backend in backends():
        if stop.is_set():
            raise Cancelled()
        if not backend:
            continue
        usable = True
        try:
            devices = list(usb.core.find(find_all=True, idVendor=0x0FCF, backend=backend))
        except usb.core.USBError as exc:
            reason = f'{name} · {exc}'
            continue
        for dev in devices:
            vidpid = (dev.idVendor, dev.idProduct)
            if vidpid not in USB_IDS:
                continue
            found = True
            wire = None
            try:
                wire = Transport(dev, name)
                if wire.label not in details:
                    details = details + [wire.label]
                report('starting', 'Настраиваю непрерывный приём ANT+…', details)
                radio = Radio(wire, stop)
                for attempt in range(2):
                    try:
                        radio.start()
                        break
                    except RadioError:
                        if attempt or stop.is_set():
                            raise
                        radio = Radio(wire, stop)
                report('live', 'Приём ANT+ включён', details)
                radio.run(deliver)
                return
            except Cancelled:
                raise
            except RadioError as exc:
                reason = str(exc)
            except (usb.core.USBError, ValueError, StopIteration, OSError, AssertionError) as exc:
                reason = f'{name} · {str(exc) or type(exc).__name__}'
                if wire is not None:
                    raise RadioError('Связь с USB прервалась. Вставь приёмник заново и повтори. ' + reason) from exc
            finally:
                if wire is not None:
                    wire.close()
                else:
                    with suppress(Exception):
                        usb.util.dispose_resources(dev)
    if found:
        raise RadioError('Не удалось запустить приём. Закрой Zwift, Garmin Express и другие программы с ANT+. ' + reason)
    if not usable:
        raise RadioError('Не найдена библиотека USB. Проверь драйвер ANT+ в Windows. Если он уже работает в Zwift, см. раздел «USB» в инструкции.')
    raise RadioError('Не найден доступный ANT USB2 или USB-m. Проверь порт, закрой Zwift и Garmin Express, затем повтори. ' + reason)
