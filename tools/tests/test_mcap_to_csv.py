"""Run: python3 -m unittest discover -s tools/tests -v"""
import csv
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse

import numpy as np
from rosbags.rosbag2 import Writer, StoragePlugin
from rosbags.typesys import Stores, get_types_from_msg, get_typestore

SCRIPT = Path(__file__).resolve().parents[1] / 'mcap_to_csv.py'
sys.path.insert(0, str(SCRIPT.parent))
from mcap_to_csv import main, resolve_local, write_csv


class ConversionTest(unittest.TestCase):
    def test_gps_lookup_and_cached_result(self):
        payload = {'features': [{'properties': {
            'district': 'Jurujuba\n', 'city': 'Niterói', 'state': 'Rio de Janeiro',
            'country': 'Brasil',
        }}]}
        with tempfile.TemporaryDirectory() as temp, patch('mcap_to_csv.urlopen') as lookup:
            lookup.return_value.__enter__.return_value.read.return_value = json.dumps(payload).encode()
            expected = 'Jurujuba, Niterói, Rio de Janeiro, Brasil'
            self.assertEqual(resolve_local(-22.9, -43.1, Path(temp)), expected)
            self.assertEqual(resolve_local(-22.9, -43.1, Path(temp)), expected)
            lookup.assert_called_once()
            request = lookup.call_args.args[0]
            query = parse_qs(urlparse(request.full_url).query)
            self.assertEqual(query['lat'], ['-22.9000000'])
            self.assertEqual(query['lon'], ['-43.1000000'])
            self.assertEqual(lookup.call_args.kwargs['timeout'], 5)

    def test_lookup_failure_uses_coordinates(self):
        with tempfile.TemporaryDirectory() as temp:
            for error in [URLError('offline'), TimeoutError('timeout')]:
                with self.subTest(error=error), patch('mcap_to_csv.urlopen', side_effect=error):
                    self.assertEqual(resolve_local(-22.9, -43.1, Path(temp)),
                                     'GPS: -22.9000000, -43.1000000')
            for body in [b'{broken', b'{}', b'null', b'{"features": []}',
                         b'{"features": [{"properties": {"city": 42}}]}']:
                with self.subTest(body=body), patch('mcap_to_csv.urlopen') as lookup:
                    lookup.return_value.__enter__.return_value.read.return_value = body
                    self.assertEqual(resolve_local(-22.9, -43.1, Path(temp)),
                                     'GPS: -22.9000000, -43.1000000')

    def test_interrupted_csv_is_not_published_and_can_be_retried(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / 'mission.csv'
            with patch('mcap_to_csv.csv.DictWriter.writerows', side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    write_csv(output, [{'mission_id': 'TEST'}])
            self.assertEqual(list(Path(temp).iterdir()), [])
            write_csv(output, [{'mission_id': 'TEST'}])
            original = output.read_bytes()
            with self.assertRaises(FileExistsError):
                write_csv(output, [{'mission_id': 'OTHER'}])
            self.assertEqual(output.read_bytes(), original)

    def test_sampling_invalid_gps_stale_sensors_and_water_mapping(self):
        store = get_typestore(Stores.ROS2_HUMBLE)
        water_type = 'innoboat_msgs/msg/WaterQuality'
        store.register(get_types_from_msg(
            'std_msgs/Header header\nfloat32 salinity\nfloat32 ph\n'
            'float32 turbidity\nfloat32 temperature\nfloat32 dissolved_oxygen\n',
            water_type,
        ))
        types = store.types
        header = types['std_msgs/msg/Header'](types['builtin_interfaces/msg/Time'](0, 0), '')
        gps_type = 'sensor_msgs/msg/NavSatFix'
        depth_type = 'sensor_msgs/msg/Range'

        def gps(status=0):
            return types[gps_type](header, types['sensor_msgs/msg/NavSatStatus'](status, 1),
                                   -22.9, -43.1, 0., np.zeros(9), 0)

        water = types[water_type](header, 30., 7.5, 2., 25., 6.)
        depth = types[depth_type](header, 0, .5, 0., 10., 4.)
        bad_depth = types[depth_type](header, 0, .5, 0., 10., 20.)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # Two segments deliberately named in reverse chronological order.
            for name, events in [
                ('z', [(0, '/sonda', water), (0, '/altimetro', depth),
                       (1, '/nav/fix', gps()), (2, '/nav/fix', gps(-1))]),
                ('a', [(6, '/nav/fix', gps()), (7, '/sonda', water),
                       (7, '/altimetro', bad_depth), (11, '/nav/fix', gps())]),
            ]:
                with Writer(root / name, version=9, storage_plugin=StoragePlugin.MCAP) as w:
                    connections = {
                        topic: w.add_connection(topic, typ, typestore=store)
                        for topic, typ in [('/nav/fix', gps_type), ('/sonda', water_type),
                                           ('/altimetro', depth_type)]
                    }
                    for seconds, topic, msg in events:
                        c = connections[topic]
                        w.write(c, (1796912520 + seconds) * 10**9,
                                store.serialize_cdr(msg, c.msgtype))
                for file in (root / name).glob('*.mcap'):
                    file.rename(root / f'{name}.mcap')
            command = [sys.executable, str(SCRIPT), '--mcap-path', str(root),
                       '--mission-id', 'TEST', '--no-frames',
                       '--out-dir', str(root / 'out')]
            partial_frames = root / 'out/frames/TEST'
            partial_frames.mkdir(parents=True)
            (partial_frames / 'v-interrupted.jpg').write_bytes(b'partial')
            stdout = io.StringIO()
            with patch.object(sys, 'argv', command[1:]), redirect_stdout(stdout), \
                    patch('mcap_to_csv.resolve_local', return_value='Niterói, Brasil') as lookup:
                main()
            lookup.assert_called_once_with(-22.9, -43.1, root / 'out/.geocoding-cache')
            self.assertIn('Frames parciais encontrados', stdout.getvalue())
            with (root / 'out/missao-TEST.csv').open() as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 3)
            self.assertEqual([r['timestamp'][-2:] for r in rows], ['01', '06', '11'])
            self.assertTrue(all(row['local'] == 'Niterói, Brasil' for row in rows))
            self.assertEqual(rows[0]['mono_p'], '4.000')
            self.assertEqual(rows[0]['ph'], '7.500')
            self.assertEqual(rows[0]['oxigenio_dissolvido'], '6.000')
            self.assertEqual(rows[0]['temperatura'], '25.000')
            self.assertEqual(rows[0]['turbidez'], '2.000')
            self.assertEqual(rows[0]['salinidade'], '30.000')
            self.assertEqual(rows[1]['ph'], '')
            self.assertEqual(rows[1]['mono_p'], '')
            self.assertEqual(rows[2]['ph'], '7.500')
            self.assertEqual(rows[2]['mono_p'], '')
            self.assertTrue(all(r['frame_v'] == r['frame_r'] == r['multi_p'] == '' for r in rows))
            self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)


if __name__ == '__main__':
    unittest.main()
