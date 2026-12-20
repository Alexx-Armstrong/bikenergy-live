"""Проверки можно запускать без доступа к USB и без реальных спортсменов."""
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
import json
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import telemetry as t
import bikenergy as app
import receiver


def pkt(code, number, data, flags=0x80):
    ext = bytes([number & 255, (number >> 8) & 255, code, 1 | ((number >> 16) << 4)])
    return b'\0'+bytes(data)+bytes([flags])+ext


def power(w=250, rpm=91, event=1):
    return [16, event, 255, rpm, 0, 0, w & 255, w >> 8]


def trainer(w=240, rpm=89, event=1):
    return [25, event, rpm, 45, 0, w & 255, 0xA0 | (w >> 8), 0x30]


def hr(n=157):
    return [0x82, 0, 0, 0, 1, 2, 3, n]


class ParserTests(unittest.TestCase):
    def test_split_realistic_stream(self):
        msg=t.frame(0x4E, pkt(11, 45312, power()))
        other=t.frame(0x4E, pkt(120, 45312, hr()))
        buf=t.Frames()
        self.assertEqual(buf.push(b'123'+msg[:6]),[])
        self.assertEqual(buf.push(msg[6:]+other),[(0x4E,msg[3:-1]),(0x4E,other[3:-1])])

    def test_recover_after_noise_and_corruption(self):
        buf=t.Frames()
        self.assertEqual(buf.push(bytes.fromhex('a4 01 4a 00 00 a4 01 4a 00 ef')),[(0x4A,b'\0')])
        self.assertEqual(buf.bad,1)

    def test_ignored_unidentified_and_other_devices(self):
        p=t.Pool()
        p.accept(0x4E,b'\0'+bytes(hr()),0)
        p.accept(0x4E,pkt(16,54,power()),0)
        self.assertEqual(p.snapshot(1),[])
        self.assertEqual(p.missing_id,1)

    def test_id_and_legacy_messages(self):
        full=pkt(11|128,0x12345,power(),0xE0)
        self.assertEqual(t.unpack(0x4E,full+b'123456')[:2],(11,0x12345))
        self.assertEqual(t.unpack(0x5D,b'\0'+full[10:14]+bytes(power())),(11,0x12345,bytes(power())))

    def test_group(self):
        p=t.Pool()
        stream=t.Frames()
        for event in range(60):
            for j in range(8):
                dev=11 if not j else 17
                watts=(power if dev==11 else trainer)(235+j*9,j+83,event)
                for code,data in ((dev,watts),(120,hr(142+j))):
                    for kind,payload in stream.push(t.frame(0x4E,pkt(code,1300+j,data))):
                        p.accept(kind,payload,event/4)
        allsrc={s['key']:s for s in p.snapshot(15)}
        self.assertEqual(len(allsrc),16)
        for j in range(8):
            m=allsrc[f'{17 if j else 11}:{1300+j}']
            self.assertEqual((m['w'],m['avg'],m['c']),(235+j*9,235+j*9,j+83))
            self.assertEqual(allsrc[f'120:{1300+j}']['h'],142+j)
        self.assertTrue(all(s['w']==s['h']==s['c']==None for s in p.snapshot(21)))

    def test_invalid(self):
        for code,page in [(120,hr(0)),(120,hr(255)),(17,trainer(4095,255)),(11,power(65535,255))]:
            s=t.Source(code,123)
            s.update(bytes(page),0)
            snap=s.snapshot(1)
            self.assertEqual([snap[k] for k in ('w','h','c','avg')],[None]*4)

    def test_non_data_frames_do_not_keep_old_values(self):
        s=t.Source(17,10)
        s.update(bytes(trainer()),1)
        s.update(bytes([16]*8),5)
        self.assertTrue(s.snapshot(7)['alive'])
        self.assertIsNone(s.snapshot(7)['w'])
        self.assertIsNone(s.snapshot(7)['c'])

    def test_rolling_coast_and_disconnect(self):
        s=t.Source(11,10)
        for i in range(4):
            s.update(bytes(power(100+i*10,90,i)),i)
        self.assertEqual(s.snapshot(3.1)['avg'],120)
        s.update(bytes(power(130,90,3)),7)
        self.assertEqual(s.snapshot(7)['c'],0)
        self.assertEqual(s.snapshot(7)['w'],0)
        self.assertIsNone(s.snapshot(13)['w'])
        s.update(bytes(power(205,72,3)),15)
        self.assertEqual(s.snapshot(15)['w'],205)

    def test_cadence_wrap(self):
        for code in (121,122):
            s=t.Source(code,501)
            for i,(clock,rev) in enumerate([(65500,65535),(732,0)]):
                data=clock.to_bytes(2,'little')+rev.to_bytes(2,'little')
                s.update(data+bytes(4) if code==121 else bytes(4)+data,i)
            self.assertEqual(s.snapshot(1)['c'],80)

    def test_torque(self):
        s=t.Source(11,10)
        s.update(bytes([18,0,1,90,0,0,0,0]),1)
        s.update(bytes([18,1,2,90,0,4,0,2]),2)
        self.assertEqual(s.snapshot(2)['w'],201)


class FakeWire:
    def __init__(self):
        self.commands=[]
        self.pending=[]
    def send(self,kind,data):
        self.commands.append((kind,bytes(data)))
        response=t.frame(0x6F,[0]) if kind==0x4A else t.frame(0x40,[0,kind,0])
        self.pending.append(response)
    def read(self):
        return self.pending.pop(0)


class FakeEvent:
    def wait(self, *args):return False
    def is_set(self):return False


class RadioTests(unittest.TestCase):
    def test_commands_local_only(self):
        wire=FakeWire()
        radio=receiver.Radio(wire,FakeEvent())
        radio.start()
        self.assertEqual([c[0] for c in wire.commands],[0x4a,0x46,0x42,0x51,0x66,0x45,0x5b])
        self.assertEqual(wire.commands[2],(0x42,b'\0\0\0'))
        self.assertEqual(wire.commands[-1],(0x5B,b'\0\1'))
        self.assertFalse({0x4e,0x4f,0x50}.intersection(receiver.ACTIVATION))
        with self.assertRaises(ValueError):
            receiver.Transport.send(None,0x4F,[0]*9)

    def test_refused_scan(self):
        wire=FakeWire()
        wire.pending.append(t.frame(0x40,[0,0x5B,0x28]))
        with self.assertRaisesRegex(receiver.RadioError,'0x28'):
            receiver.Radio(wire,FakeEvent()).command(0x5B,[0])

    def test_stop_start(self):
        ready=Event()
        def radio(stop,report,deliver):
            report('live','OK')
            deliver([(0x4E,pkt(11,654,power()))],0)
            ready.set()
            stop.wait(2)
        with TemporaryDirectory() as tmp:
            console=app.Console(Path(tmp)/'r.json',radio)
            for attempt in range(2):
                ready.clear()
                console.start()
                self.assertTrue(ready.wait(1))
                self.assertEqual(console.snapshot()['sensors'][0]['w'],250)
                console.halt()
                self.assertEqual(console.snapshot()['sensors'],[])
                self.assertEqual(console.snapshot()['mode'],'idle')

    def test_usb_backend_no_hardware(self):
        with patch.object(receiver, 'backends', return_value=[]):
            with self.assertRaisesRegex(receiver.RadioError, 'USB'):
                receiver.scan(Event(),lambda *args: None,lambda *args: None)


class ProfileTests(unittest.TestCase):
    def test_own_sources_no_duplicates(self):
        one=dict(id='a',name='Саша',p='11:1529',c='17:551',h='120:101',ftp=265)
        self.assertEqual(app.check_profiles([one])[0]['p'],'11:1529')
        two=dict(id='b',name='Маша',p='17:735',h=one['h'])
        with self.assertRaises(ValueError):
            app.check_profiles([one,two])
        with self.assertRaises(ValueError):
            app.check_profiles([{**one,'h':'11:155'}])

    def test_disk(self):
        with TemporaryDirectory() as tmp:
            file=Path(tmp)/'r.json'
            console=app.Console(file)
            console.save([dict(id='x',name='Саша',p='11:101',h='120:123')],0)
            with self.assertRaises(ValueError):
                console.save([],0)
            self.assertEqual(app.Console(file).riders[0]['name'],'Саша')
            self.assertNotIn('sensors',file.read_text('utf-8'))
            file.write_text('{}')
            with self.assertRaises(ValueError):
                app.Console(file).save([],0)
            self.assertEqual(file.read_text(),'{}')


if __name__=='__main__':
    unittest.main()
