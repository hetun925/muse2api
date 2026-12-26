"""Offline scheduling, budget, persistence and provenance regressions."""
import json
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix='muse-scheduler-test-')
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY='scheduler-test', MUSE2API_AUTO_UPDATE='0')
import app


class VersionReportingTests(unittest.TestCase):
    def test_fastapi_version_matches_version_json(self):
        local = json.loads((ROOT / 'version.json').read_text(encoding='utf-8'))
        self.assertEqual(app.app.version, local['version'])

    def test_version_fallbacks_never_report_stale_release(self):
        expected = json.loads((ROOT / 'version.json').read_text(encoding='utf-8'))['version']
        real_open = open

        def fake_open(path, *args, **kwargs):
            if str(path).endswith('version.json'):
                raise FileNotFoundError('fixture')
            return real_open(path, *args, **kwargs)

        with patch('builtins.open', side_effect=fake_open):
            self.assertEqual(app._runtime_app_version(), expected)
            self.assertEqual(app._read_local_version()['version'], expected)

    def test_newer_local_version_does_not_offer_downgrade(self):
        seen = []
        def get(url, **kwargs):
            if 'api.github.com' in url:
                seen.append(url)
                return SimpleNamespace(raise_for_status=lambda:None, json=lambda:[{
                    'sha':'bacdef01234ef', 'commit':{'message':'remote v1.6.17',
                    'committer':{'date':'2026-12-17T07:40:56Z'}}}])
            return SimpleNamespace(raise_for_status=lambda:None, json=lambda:{'version':'1.6.17'})
        with patch.object(app, '_read_local_version', return_value={'version':'1.6.18'}), \
             patch.object(app, '_git', return_value=SimpleNamespace(returncode=0, stdout='')), \
             patch.dict(os.environ, {'MUSE2API_BUILD_SHA':''}), patch('requests.get', side_effect=get):
            result = app._check_update_sync(force=True)
        self.assertFalse(result['has_update'])
        self.assertTrue(result['up_to_date'])

    def test_older_local_version_offers_update(self):
        def get(url, **kwargs):
            if 'api.github.com' in url:
                return SimpleNamespace(raise_for_status=lambda:None, json=lambda:[{
                    'sha':'bacdef01234ef', 'commit':{'message':'remote v1.6.19',
                    'committer':{'date':'2026-12-18T00:00:00Z'}}}])
            return SimpleNamespace(raise_for_status=lambda:None, json=lambda:{'version':'1.6.19'})
        with patch.object(app, '_read_local_version', return_value={'version':'1.6.18'}), \
             patch.dict(os.environ, {'MUSE2API_BUILD_SHA':''}), patch('requests.get', side_effect=get):
            result = app._check_update_sync(force=True)
        self.assertTrue(result['has_update'])

    def test_managed_same_version_commit_drift_is_not_update(self):
        def get(url, **kwargs):
            if 'api.github.com' in url:
                return SimpleNamespace(raise_for_status=lambda:None, json=lambda:[{
                    'sha':'bacdef01234ef', 'commit':{'message':'docs only',
                    'committer':{'date':'2026-12-18T00:00:00Z'}}}])
            return SimpleNamespace(raise_for_status=lambda:None, json=lambda:{'version':'1.6.19'})
        with patch.object(app, '_read_local_version', return_value={'version':'1.6.19'}), \
             patch.object(app, 'MANAGED_DEPLOYMENT', True), \
             patch.dict(os.environ, {'MUSE2API_BUILD_SHA':'1111111111'}), \
             patch('requests.get', side_effect=get):
            result = app._check_update_sync(force=True)
        self.assertFalse(result['has_update'])

    def test_version_check_never_upgrades_or_masks_version(self):
        app._UPDATE_CACHE['ts']=0
        def get(url,**kwargs):
            body={'version':'1.6.10'} if 'raw.githubusercontent' in url else [{'sha':'abcdef01234','commit':{'message':'fix','committer':{'date':'2026-11-13'}}}]
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:body)
        with patch.object(app,'_read_local_version',return_value={'version':'1.6.9'}),patch.dict(os.environ,{'MUSE2API_BUILD_SHA':'1234567890'}),patch('requests.get',side_effect=get),patch.object(app,'_upgrade_from_github_sync') as upgrade:
            result=app._check_update_sync(force=True)
        self.assertEqual(result['local_version'],'1.6.9');self.assertEqual(result['remote_version'],'1.6.10')
        self.assertEqual(result['local_sha'],'1234567');self.assertTrue(result['has_update']);self.assertFalse(result['up_to_date'])
        upgrade.assert_not_called()
        with patch('requests.get',side_effect=ConnectionError('offline')):
            result=app._check_update_sync(force=True)
        self.assertIsNone(result['up_to_date']);self.assertTrue(result['check_error'])

    def test_managed_upgrade_is_blocked(self):
        with patch.object(app,'MANAGED_DEPLOYMENT',True),patch('requests.get') as get:
            with self.assertRaises(app.HTTPException) as cm:app._upgrade_from_github_sync()
        self.assertEqual(cm.exception.status_code,409);get.assert_not_called()

    def test_failed_upgrade_does_not_record_remote_as_installed(self):
        target='a'*40
        marker=Path(HOME.name)/'failed-installed-sha'
        broken=SimpleNamespace(check_returncode=lambda:(_ for _ in ()).throw(RuntimeError('git failed')))
        app.store.tasks={}
        with patch.object(app,'MANAGED_DEPLOYMENT',False),patch.object(app,'_check_update_sync',return_value={'remote_commit':target}), \
             patch.object(app,'_ensure_git_repo'),patch.object(app,'_git',return_value=broken), \
             patch.object(app,'_installed_sha_file',return_value=str(marker)),patch('requests.get',return_value=SimpleNamespace(status_code=503)):
            with self.assertRaises(app.HTTPException) as cm:app._upgrade_from_github_sync()
        self.assertEqual(cm.exception.status_code,502)
        self.assertFalse(marker.exists())

    def test_github_proxy_prefix_and_update_proxy_and_token_guard(self):
        seen=[]
        def get(url,**kwargs):
            seen.append((url,kwargs))
            if url.startswith('https://gh-proxy.test/https://api.github.com/'):
                # Simulate common gh-proxy deployments that block api.github.com with 403
                return SimpleNamespace(status_code=403,raise_for_status=lambda:(_ for _ in ()).throw(RuntimeError('403')))
            body={'version':'1.6.19'} if 'version.json' in url else [{'sha':'abcdef01234'*4,'commit':{'message':'feat','committer':{'date':'2026-12-23'}}}]
            return SimpleNamespace(status_code=200,raise_for_status=lambda:None,json=lambda:body)
        with patch.dict(os.environ,{
            'GITHUB_PROXY_PREFIX':'https://gh-proxy.test/',
            'GITHUB_UPDATE_PROXY':'http://127.0.0.1:7890',
            'GITHUB_TOKEN':'',
            'MUSE2API_BUILD_SHA':'1234567890',
        }),patch.object(app,'_read_local_version',return_value={'version':'1.6.18'}),patch('requests.get',side_effect=get):
            result=app._check_update_sync(force=True)
        self.assertEqual(result['remote_version'],'1.6.19')
        self.assertTrue(any(u.startswith('https://gh-proxy.test/https://raw.githubusercontent.com/') for u,_ in seen),seen)
        self.assertTrue(any(u==f'https://api.github.com/repos/{app.REPO_SLUG}/commits' for u,_ in seen),seen)
        self.assertTrue(all(kw.get('proxies')=={'http':'http://127.0.0.1:7890','https':'http://127.0.0.1:7890'} for _,kw in seen))

        # When GITHUB_TOKEN is set without allow-token opt-in, public mirror prefix must be skipped
        seen.clear()
        with patch.dict(os.environ,{
            'GITHUB_PROXY_PREFIX':'https://gh-proxy.test/',
            'GITHUB_TOKEN':'ghp_secret_token_do_not_leak',
            'MUSE2API_BUILD_SHA':'1234567890',
        }),patch.object(app,'_read_local_version',return_value={'version':'1.6.18'}),patch('requests.get',side_effect=get):
            app._check_update_sync(force=True)
        self.assertTrue(all(not u.startswith('https://gh-proxy.test/') for u,_ in seen),seen)

    def test_remote_version_falls_back_to_github_contents_api(self):
        import base64
        payload_json = json.dumps({'version': '1.6.33', 'highlights': ['fallback ok']})
        b64_content = base64.b64encode(payload_json.encode('utf-8')).decode('ascii')

        def get(url, **kwargs):
            if 'raw.githubusercontent.com' in url:
                raise ConnectionError('raw blocked')
            if '/contents/version.json' in url:
                return SimpleNamespace(
                    status_code=200,
                    raise_for_status=lambda: None,
                    json=lambda: {'content': b64_content},
                )
            return SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: [{'sha': 'b' * 40, 'commit': {'message': 'release', 'committer': {'date': '2026-12-26T00:00:00Z'}}}],
            )

        with patch.object(app, '_read_local_version', return_value={'version': '1.6.32'}), \
             patch.dict(os.environ, {'MUSE2API_BUILD_SHA': 'a' * 40}), \
             patch('requests.get', side_effect=get):
            result = app._check_update_sync(force=True)
        self.assertEqual(result['remote_version'], '1.6.33')
        self.assertEqual(result['highlights'], ['fallback ok'])
        self.assertEqual(result['check_error'], '')
        self.assertTrue(result['has_update'])

    def test_local_installed_sha_overrides_build_sha_after_hot_upgrade(self):
        marker = Path(HOME.name) / '.local-installed-sha-test'
        marker.write_text('f' * 40, encoding='utf-8')
        try:
            def get(url, **kwargs):
                if 'raw.githubusercontent.com' in url:
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {'version': '1.6.33'})
                return SimpleNamespace(
                    status_code=200,
                    raise_for_status=lambda: None,
                    json=lambda: [{'sha': 'f' * 40, 'commit': {'message': 'same', 'committer': {'date': '2026-12-26T00:00:00Z'}}}],
                )

            with patch.object(app, '_local_installed_sha_file', return_value=str(marker)), \
                 patch.object(app, '_read_local_version', return_value={'version': '1.6.33'}), \
                 patch.dict(os.environ, {'MUSE2API_BUILD_SHA': '1' * 40}), \
                 patch('requests.get', side_effect=get):
                result = app._check_update_sync(force=True)
            self.assertEqual(result['local_sha'], 'fffffff')
            self.assertFalse(result['has_update'])
        finally:
            marker.unlink(missing_ok=True)


if __name__=="__main__":unittest.main(verbosity=2)
