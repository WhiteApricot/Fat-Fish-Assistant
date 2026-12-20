import json
from pathlib import Path
import tempfile
import unittest

from fat_fish_management.errors import Fault
from fat_fish_management.llbot import check_install, direct_environment, ONEBOT_PLUGIN, MEDIA_PLUGIN, LLBOT_ARGS


class LLBotSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.private = self.root / 'private'
        self.private.mkdir()
        (self.root / 'data').mkdir()
        self.auth = self.private / 'auth'
        self.auth.write_text('fixture.auth.key\n', encoding='utf-8-sig')
        (self.private / 'onebot-token.txt').write_text('fixture-reverse')
        self.platform = dict(enable=True, type='aiocqhttp', id='feiyu-onebot',
                             ws_reverse_port=6201, ws_reverse_host='127.0.0.1',
                             ws_reverse_token='fixture-reverse')
        self.route = dict(provider='astrbot', platform='qq', instance='feiyu-onebot', bot='12345')
        self.conn = dict(type='ws-reverse', enable=True, url='ws://127.0.0.1:6201/ws', token='fixture-reverse')
        self.nt = dict(name='@luckylillia-dev/plugin-nt-protocol', config=dict(autoLoginUin=12345))
        self.media = dict(name=MEDIA_PLUGIN)
        self.ob = dict(name=ONEBOT_PLUGIN, config=dict(connect=[self.conn]))
        (self.private / 'bot-identity.json').write_text(json.dumps(dict(bot_id='12345')))
        self.save()

    def test_signature_route_override(self):
        route = self.private / 'llbot-sign-cdn.txt'
        self.assertNotIn('NTQQ_SIGN_CDN', direct_environment(self.root, self.auth))
        for cdn in ('china', 'cf'):
            route.write_text(cdn + '\n', encoding='utf-8-sig')
            self.assertEqual(direct_environment(self.root, self.auth)['NTQQ_SIGN_CDN'], cdn)
        route.write_text('https://other.invalid')
        with self.assertRaises(Fault):
            direct_environment(self.root, self.auth)

    def save(self):
        (self.root / 'data/cmd_config.json').write_text(json.dumps(dict(platform=[self.platform])))
        (self.private / 'ffa-communication.json').write_text(json.dumps(dict(schema=2, providers=[
            self.route, dict(platform='lark')])))
        (self.root / 'plugins.json').write_text(json.dumps(dict(entries=[self.nt, self.ob, self.media])))

    def test_direct_loopback_and_live_config_shape(self):
        env = direct_environment(self.root, self.auth)
        self.assertEqual(env['NTQQ_MODE'], 'direct')
        self.assertEqual(env['NTQQ_ACCOUNT'], '12345')
        self.assertEqual(env['LLBOT_WEBUI_HOST'], '127.0.0.1')
        self.assertEqual(env['ONEBOT_WS_REVERSE_URL'], self.conn['url'])
        self.assertEqual(env['AUTH_TOKEN'], 'fixture.auth.key')
        check_install(self.root, self.root, self.auth)

    def test_media_plugin_is_required_and_no_credentials_in_args(self):
        self.assertEqual(LLBOT_ARGS, ('--plugin', ONEBOT_PLUGIN + ',' + MEDIA_PLUGIN, '--ntqq-mode=direct'))
        self.media['disabled'] = True
        self.save()
        with self.assertRaisesRegex(Fault, 'FFmpeg'):
            check_install(self.root, self.root, self.auth)

    def test_wrong_endpoint_token_or_duplicate(self):
        for key, bad in [('type', 'ws'), ('enable', False), ('url', 'ws://example.invalid/ws'),
                         ('token', 'other-secret')]:
            with self.subTest(key=key):
                self.ob['config']['connect'] = [{**self.conn, key: bad}]
                self.save()
                with self.assertRaises(Fault) as caught:
                    check_install(self.root, self.root, self.auth)
                self.assertNotIn('secret', str(caught.exception))
        self.ob['config']['connect'] = [self.conn, self.conn]
        self.save()
        with self.assertRaises(Fault):
            check_install(self.root, self.root, self.auth)

    def test_account_and_plugin_drift(self):
        self.nt['disabled'] = True
        self.save()
        with self.assertRaises(Fault):
            check_install(self.root, self.root, self.auth)
        self.nt['disabled'] = False
        self.nt['config']['autoLoginUin'] = 99999
        self.save()
        with self.assertRaises(Fault):
            check_install(self.root, self.root, self.auth)
        self.route['bot'] = '99999'
        self.save()
        with self.assertRaises(Fault):
            direct_environment(self.root, self.auth)

    def test_local_only_listener_and_distinct_credentials(self):
        for port in (0, 6201, 65536):
            with self.assertRaises(Fault):
                direct_environment(self.root, self.auth, webui_port=port)
        for value in ('', 'fixture-reverse', 'x\nY=1'):
            self.auth.write_text(value)
            with self.assertRaises(Fault):
                direct_environment(self.root, self.auth)
        self.auth.write_text('other')
        self.platform['ws_reverse_host'] = '0.0.0.0'
        self.save()
        with self.assertRaises(ValueError):
            direct_environment(self.root, self.auth)
