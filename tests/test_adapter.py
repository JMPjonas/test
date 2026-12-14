import base64
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'themerr'))
from ingress import rewrite_json, rewrite_text
from start import copy_logs, prepare


class PersistenceTests(unittest.TestCase):
    def test_key_and_configuration_survive_restart(self):
        with tempfile.TemporaryDirectory() as root:
            config, data = Path(root) / 'config', Path(root) / 'data'
            key, _ = prepare(config, data)
            first = key.read_bytes()
            self.assertEqual(len(base64.urlsafe_b64decode(first)), 32)
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            self.assertNotEqual(key.parent, config)
            (config / 'config.ini').write_text('custom configuration')
            prepare(config, data)
            self.assertEqual(key.read_bytes(), first)
            self.assertEqual((config / 'config.ini').read_text(), 'custom configuration')

    def test_key_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            config, data = Path(root) / 'config', Path(root) / 'data'
            key, _ = prepare(config, data)
            key.unlink()
            key.symlink_to(config / 'config.ini')
            with self.assertRaises(RuntimeError):
                prepare(config, data)

    def test_setup_secret_is_not_logged(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / 'setup-token'
            output = StringIO()
            with redirect_stdout(output):
                copy_logs(StringIO('Create account: https://127.0.0.1:9494/setup?token=TEST_ONLY_SECRET\n'), target)
            self.assertNotIn('TEST_ONLY_SECRET', output.getvalue())
            self.assertEqual(target.read_text(), 'TEST_ONLY_SECRET')
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)


class RewriteTests(unittest.TestCase):
    prefix = '/api/hassio_ingress/test/ui'

    def test_relative_absolute_and_root_links(self):
        source = '<a href="/">a</a><script src="https://test.example/web/a.js"></script>'
        source += '<a href="/servers">b</a>fetch(`/api/jobs`)'
        result = rewrite_text(source, self.prefix, 'test.example')
        self.assertIn('href="' + self.prefix + '/"', result)
        self.assertIn('src="' + self.prefix + '/web/a.js"', result)
        self.assertIn('fetch(`' + self.prefix + '/api/jobs`)', result)
        self.assertNotIn(self.prefix + self.prefix, result)

    def test_external_links_and_media_paths_are_unchanged(self):
        source = '<a href="https://external.example/api/a">x</a>"/media/Film"'
        self.assertEqual(rewrite_text(source, self.prefix, 'test.example'), source)
        source = {'path': '/media/Film', 'redirect': '/servers'}
        self.assertEqual(rewrite_json(source, self.prefix),
                         {'path': '/media/Film', 'redirect': self.prefix + '/servers'})


if __name__ == '__main__':
    unittest.main()
