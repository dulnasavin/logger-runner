"""Staging must validate code without activating collection or Neon."""
import json
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[1]


class DraftSafetyTests(unittest.TestCase):
    def test_exchange_entry_points_stay_manual_and_main_guarded(self):
        for name in ('binance_live_102.yml','kraken_live_102.yml','market_ready.yml'):
            text=(ROOT/'.github/workflows'/name).read_text()
            self.assertIn('workflow_dispatch:',text)
            self.assertNotIn('schedule:',text)
            self.assertIn("github.ref == 'refs/heads/main'",text)

    def test_validation_has_no_external_writes_or_private_credentials(self):
        text=(ROOT/'.github/workflows/draft-regression.yml').read_text()
        self.assertIn('contents: read',text)
        self.assertNotIn('secrets.',text)
        self.assertNotIn('schedule:',text)
        self.assertNotIn('git push',text)
        self.assertNotIn('sync_to_neon',text)

    def test_draft_keeps_neon_disabled_and_legacy_mode(self):
        release=json.loads((ROOT/'config/production-release.json').read_text())
        self.assertEqual(release['capabilities']['neon'],'disabled')
        self.assertEqual(release['capabilities']['neon_schema'],'disabled')
        self.assertEqual(json.loads((ROOT/'config/five_minute_collection.json').read_text())['mode'],'legacy')

    def test_exchange_and_ready_source_pins_agree(self):
        pin=json.loads((ROOT/'config/production-release.json').read_text())['private_commit_sha']
        for name in ('binance_live_102.yml','kraken_live_102.yml','market_ready.yml'):
            self.assertIn('HISTORY_CODE_SHA: '+pin,(ROOT/'.github/workflows'/name).read_text())

    def test_vpn_helpers_install_locked_dependencies_before_importing_recovery(self):
        text=(ROOT/'.github/actions/market-live-network/action.yml').read_text()
        self.assertIn('--require-hashes --only-binary=:all:',text)
        self.assertLess(text.index('python -m pip install'),text.index('Bootstrap and verify S2'))


if __name__=='__main__':unittest.main()
