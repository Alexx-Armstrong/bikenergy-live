"""Личные зоны и привязки без физического приёмника."""
import sys
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import bikenergy as app


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name)/'riders.json'
        self.base = dict(id='a',name='Александр')

    def test_name_is_sufficient(self):
        ui=app.Console(self.cfg)
        ui.save([self.base],0)
        self.assertEqual(app.Console(self.cfg).riders,ui.riders)
        self.assertTrue(all(ui.riders[0][k]=='' for k in ('p','c','h')))

    def test_old_profile_roundtrip_and_unbind(self):
        r=dict(self.base,ftp=265,lt=165,p='11:123',c='17:567',h='120:999')
        self.cfg.write_text(json.dumps([r]), encoding='utf-8')
        ui=app.Console(self.cfg)
        self.assertFalse(ui.problem)
        loaded=ui.riders[0]
        self.assertTrue(all(loaded[key]==v for key,v in r.items()))
        self.assertEqual(loaded['hrBase'],'lt')
        self.assertIsNone(loaded['hrMax'])
        ui.save([dict(loaded,p='',c='',h='')],0)
        ui.save([*ui.riders,dict(r,id='b',name='Второй')],1)
        self.assertEqual(app.Console(self.cfg).riders[1]['p'],'11:123')
        self.assertEqual(app.Console(self.cfg).riders[0]['h'],'')

    def test_absolute_bounds_no_reference(self):
        r=dict(self.base,powerManual=True,powerBounds=[110,200,234,257,327],
               hrManual=True,hrBounds=[70,120,130,150,160,None])
        ui=app.Console(self.cfg)
        ui.save([r],0)
        profile=app.Console(self.cfg).riders[0]
        for k,v in r.items():self.assertEqual(v,profile[k])
        self.assertIsNone(profile['ftp'])
        self.assertIsNone(profile['lt'])

    def test_max_only_and_both(self):
        r=dict(self.base,hrMax=190)
        self.assertEqual(app.check_profiles([r])[0]['hrBase'],'max')
        for base in ['lt','max']:
            profile=dict(r,hrBase=base,lt=165,hrBounds=[1,110,130,150,170,190])
            app.Console(self.cfg).save([profile],0)
            self.assertEqual(app.Console(self.cfg).riders[0]['hrBase'],base)
            self.assertEqual(app.Console(self.cfg).riders[0]['hrBounds'],profile['hrBounds'])

    def test_invalid_edit_leaves_file_intact(self):
        ui=app.Console(self.cfg)
        ui.save([self.base],0)
        original=self.cfg.read_bytes()
        for args in (dict(hrMax=165,lt=165),dict(hrMax=190,lt=210),dict(hrBase='wrong'),
                     dict(hrMax=True),dict(hrMax=255),dict(hrBase='max',lt=170),
                     dict(hrManual=True),dict(powerManual=True),dict(powerManual='yes'),
                     dict(hrBounds=[0,1,2,3,4,5]),dict(hrBounds=[1,100,99,135,170,180]),
                     dict(hrBounds=[50,120,137,None,170,190]),dict(hrBounds=[50,140]),
                     dict(hrBounds=[1,110,120,130,140,255]),dict(powerBounds=[5,10,14,15,15]),
                     dict(powerBounds=[5,9.5,10,15,30]),dict(powerBounds=[True,9,15,20,30]),
                     dict(cadenceOff=True,c='121:1')):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):ui.save([dict(self.base,**args)],1)
                self.assertEqual(self.cfg.read_bytes(),original)
                self.assertEqual(ui.revision,1)
