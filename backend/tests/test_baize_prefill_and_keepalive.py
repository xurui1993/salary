import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import binding_source_auth as bsa
import platform_auth_control as pac


class FakeElement:
    def __init__(self, initial=''):
        self.value = initial
        self.fills = []

    def input_value(self, timeout=None):
        return self.value

    def fill(self, text, timeout=None):
        self.value = text
        self.fills.append(text)


class BaizePrefillAndKeepaliveTests(unittest.TestCase):
    def test_prefill_baize_fills_phone_when_saved_username_is_mobile(self):
        auth = bsa.SourceAuth()
        u_el, p_el, ph_el = FakeElement(), FakeElement(), FakeElement()
        desktop = {
            'form_id': 'f-1',
            'fields': [
                {'id': 'u1', 'role': 'username'},
                {'id': 'p1', 'role': 'password'},
                {'id': 'ph1', 'role': 'phone'},
            ],
        }
        bindings = {'u1': u_el, 'p1': p_el, 'ph1': ph_el}
        with patch.object(bsa, 'load_credentials', return_value={'username': '19326458036', 'password': 'secret'}):
            auth._prefill_baize_credentials('baize', desktop, bindings)
        self.assertEqual(u_el.value, '19326458036')
        self.assertEqual(p_el.value, 'secret')
        self.assertEqual(ph_el.value, '19326458036')
        self.assertTrue(desktop['saved_credentials_prefilled'])
        self.assertTrue(desktop['saved_account_is_mobile'])

    def test_sync_baize_fields_copies_typed_mobile_username_to_phone_on_sms(self):
        auth = bsa.SourceAuth()
        u_el, ph_el, p_el = FakeElement('13800138000'), FakeElement(''), FakeElement('pw')
        fields_list = [
            {'id': 'u1', 'role': 'username'},
            {'id': 'ph1', 'role': 'phone'},
            {'id': 'p1', 'role': 'password'},
        ]
        fields_map = {f['id']: f for f in fields_list}
        bindings = {'u1': u_el, 'ph1': ph_el, 'p1': p_el}
        auth._sync_baize_fields_before_action(
            {'fields': fields_list},
            bindings,
            fields_map,
            [{'id': 'u1', 'text': '13800138000'}],
            include_password=False,
        )
        self.assertEqual(ph_el.value, '13800138000')

    def test_sync_baize_fields_keeps_explicit_custom_phone(self):
        auth = bsa.SourceAuth()
        u_el, ph_el = FakeElement('13800138000'), FakeElement('13900139000')
        fields_list = [
            {'id': 'u1', 'role': 'username'},
            {'id': 'ph1', 'role': 'phone'},
        ]
        fields_map = {f['id']: f for f in fields_list}
        bindings = {'u1': u_el, 'ph1': ph_el}
        auth._sync_baize_fields_before_action(
            {'fields': fields_list},
            bindings,
            fields_map,
            [{'id': 'u1', 'text': '13800138000'}, {'id': 'ph1', 'text': '13900139000'}],
            include_password=False,
        )
        self.assertEqual(ph_el.value, '13900139000')

    def test_persist_refreshed_session_saves_updated_cookie_and_token(self):
        session = requests.Session()
        session.cookies.set('Yunke-Mer-Token', 'new-token-xyz', domain='merchant.shangyiworker.com', path='/')
        existing_state = {
            'cookies': [
                {
                    'name': 'Yunke-Mer-Token',
                    'value': 'old-token',
                    'domain': 'merchant.shangyiworker.com',
                    'path': '/',
                    'secure': True,
                    'expires': 1000,
                    'httpOnly': False,
                    'sameSite': 'Lax',
                }
            ],
            'origins': [],
        }
        fake_path = MagicMock()
        fake_path.exists.return_value = True
        saved_tokens = []
        saved_states = []
        with patch.object(bsa, 'state_path', return_value=fake_path), \
             patch.object(bsa, 'load_state', return_value=existing_state), \
             patch.object(bsa, 'save_token', side_effect=lambda s, t: saved_tokens.append((s, t))), \
             patch.object(bsa, 'save_state', side_effect=lambda s, st: saved_states.append((s, st))):
            changed = bsa._persist_refreshed_session('baize', session, original_token='old-token')
        self.assertTrue(changed)
        self.assertEqual(saved_tokens, [('baize', 'new-token-xyz')])
        self.assertEqual(len(saved_states), 1)
        self.assertEqual(saved_states[0][1]['cookies'][0]['value'], 'new-token-xyz')

    def test_keepalive_multi_account_slots_also_checks_active_fengshen(self):
        with patch.object(pac, 'auth_busy', return_value=False), \
             patch.object(pac.BROKER.vault, 'load', return_value={'cookies': [{'name': 'sid', 'value': '1', 'domain': '.ele.me'}]}), \
             patch.object(pac, 'check') as mock_check, \
             patch.object(pac, 'check_all_slots') as mock_slots:
            pac.keepalive_multi_account_slots()
        mock_check.assert_called_once_with('fengshen', force=True)
        self.assertEqual(mock_slots.call_count, 2)


if __name__ == '__main__':
    unittest.main()
