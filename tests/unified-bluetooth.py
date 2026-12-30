#!/usr/bin/env python3
"""Pairing security, asynchronous races and persistent-input eligibility."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
import tempfile
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'packaging/unified/runtime'))
from wc_bluetooth import Controller, Conflict, HID_UUIDS
from wc_bluetooth_identity import address_for, replacement, read_address
import wc_bluetooth

OWNER='a'*64
OTHER='b'*64
DEVICE='hci0_123456789ABC'
SECOND='hci0_23456789ABCD'


class Backend:
    def __init__(self):
        self.rows={DEVICE:dict(Address='12:34:56:78:9A:BC',Alias='Mini keyboard',adapter='hci0',Paired=False,UUIDs=[]),
                   SECOND:dict(Address='23:45:67:89:AB:CD',Alias='Other device',adapter='hci0',Paired=False,UUIDs=[])}
        self.calls=[]
        self.pair_reply=self.connect_reply=None
    def adapters(self): return [dict(id='hci0',powered=True,name='Sensor')]
    def devices(self): return deepcopy(self.rows)
    def start_scan(self,adapter):self.calls.append(('scan',adapter))
    def stop_scan(self,adapter):self.calls.append(('stop',adapter))
    def pair(self,device,reply):self.calls.append(('pair',device));self.pair_reply=reply
    def cancel_pair(self,device):self.calls.append(('cancel',device))
    def trust(self,device):self.calls.append(('trust',device));self.rows[device]['Trusted']=True
    def connect(self,device,reply):self.calls.append(('connect',device));self.connect_reply=reply;self.rows[device].update(Connected=True,InputReady=True)
    def end_bonding(self):self.calls.append(('end-bonding',None))
    def disconnect(self,device):self.calls.append(('disconnect',device))
    def forget(self,device):self.calls.append(('forget',device));self.rows[device]['Paired']=False


class BluetoothTests(unittest.TestCase):
    def setUp(self):
        self.now=0
        self.backend=Backend()
        self.c=Controller(self.backend,lambda:self.now)
    def scan(self):self.c.scan(OWNER,'hci0')
    def pair(self):self.scan();self.c.pair(OWNER,DEVICE)
    def resolve(self,uuid=None):
        self.backend.rows[DEVICE].update(Paired=True,Bonded=True,UUIDs=[uuid or next(iter(HID_UUIDS))])
        self.backend.pair_reply()
    def test_no_adapter_is_a_supported_status(self):
        self.backend.adapters=lambda:[]
        self.assertFalse(self.c.status(OWNER)['available'])
    def test_no_controller_and_no_agent_is_inventory_not_a_tool_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wc_bluetooth,'ADAPTERS',Path(tmp)), patch.object(wc_bluetooth.socket,'socket') as socket:
            socket.return_value.__enter__.return_value.connect.side_effect=FileNotFoundError()
            result=wc_bluetooth.rpc('status',OWNER)
            self.assertFalse(result['available']);self.assertEqual(result['adapters'],[])
            socket.return_value.__enter__.return_value.sendall.assert_not_called()
            with self.assertRaises(FileNotFoundError):wc_bluetooth.rpc('scan',OWNER,adapter='hci0')
    def test_present_controller_never_hides_a_broken_agent(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wc_bluetooth,'ADAPTERS',Path(tmp)), patch.object(wc_bluetooth,'DISABLED',Path(tmp)/'disabled'), patch.object(wc_bluetooth.socket,'socket') as socket:
            (Path(tmp)/'hci0').mkdir()
            socket.return_value.__enter__.return_value.connect.side_effect=ConnectionRefusedError()
            with self.assertRaises(ConnectionRefusedError):wc_bluetooth.rpc('status',OWNER)
    def test_disabled_onboard_bluetooth_returns_unavailable_status(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wc_bluetooth,'ADAPTERS',Path(tmp)), patch.object(wc_bluetooth,'DISABLED',Path(tmp)/'bluetooth-disabled'), patch.object(wc_bluetooth.socket,'socket') as socket:
            (Path(tmp)/'hci0').mkdir()
            (Path(tmp)/'bluetooth-disabled').write_text('1\n')
            socket.return_value.__enter__.return_value.connect.side_effect=FileNotFoundError()
            result=wc_bluetooth.rpc('status',OWNER)
            self.assertFalse(result['available'])
            socket.return_value.__enter__.return_value.sendall.assert_not_called()
    def test_scan_stops_after_absolute_window_even_with_polling(self):
        self.scan()
        for t in range(0,121,10):
            self.now=t;self.c.status(OWNER)
        self.assertFalse(self.c.owner)
        self.assertEqual(self.backend.calls.count(('stop','hci0')),1)
    def test_abandoned_page_expires_without_http(self):
        self.pair();self.now=21;self.c.tick()
        self.assertIn(('cancel',DEVICE),self.backend.calls)
        self.assertFalse(self.c.owner)
    def test_other_browser_cannot_extend_heartbeat(self):
        self.scan();self.now=19;self.c.status(OTHER);self.now=21;self.c.tick()
        self.assertFalse(self.c.owner)
    def test_other_browser_cannot_take_pairing_or_cancel_it(self):
        self.scan()
        with self.assertRaises(Conflict):self.c.scan(OTHER,'hci0')
        with self.assertRaises(PermissionError):self.c.pair(OTHER,DEVICE)
        self.c.cancel(OTHER);self.assertEqual(self.c.owner,OWNER)
    def test_unsolicited_device_prompt_is_rejected(self):
        self.pair()
        with self.assertRaises(PermissionError):self.c.ask(SECOND,'authorize')
        self.assertIsNone(self.c.prompt)
    def test_prompt_code_visible_only_to_starting_browser(self):
        self.pair();self.c.ask(DEVICE,'confirm','001234',reply=lambda *_:None)
        self.assertEqual(self.c.status(OWNER)['prompt']['code'],'001234')
        self.assertIsNone(self.c.status(OTHER)['prompt'])
    def test_stale_prompt_and_other_browser_cannot_answer(self):
        replies=[];self.pair();self.c.ask(DEVICE,'confirm','123456',reply=lambda *v:replies.append(v))
        prompt=self.c.prompt['id']
        with self.assertRaises(PermissionError):self.c.answer(OTHER,prompt,True)
        with self.assertRaises(ValueError):self.c.answer(OWNER,'stale',True)
        self.assertFalse(replies)
        self.c.answer(OWNER,prompt,True)
        with self.assertRaises(ValueError):self.c.answer(OWNER,prompt,True)
        self.assertEqual(replies,[(True,None)])
    def test_cancel_rejects_deferred_confirmation(self):
        replies=[];self.pair();self.c.ask(DEVICE,'authorize',reply=lambda *v:replies.append(v))
        self.c.cancel(OWNER)
        self.assertEqual(replies,[(False,None)])
        self.assertIsNone(self.c.prompt)
    def test_no_code_pairing_is_not_auto_accepted(self):
        replies=[];self.pair();self.c.ask(DEVICE,'authorize',reply=lambda *v:replies.append(v))
        self.c.status(OWNER);self.assertFalse(replies)
    def test_passkey_exact_six_digits_and_leading_zero_preserved(self):
        replies=[];self.pair();self.c.ask(DEVICE,'passkey',reply=lambda *v:replies.append(v))
        prompt=self.c.prompt['id']
        for code in ('12345','1234567','-12345','１２３４５６','abc123'):
            with self.assertRaises(ValueError):self.c.answer(OWNER,prompt,True,code)
        self.c.answer(OWNER,prompt,True,'001234')
        self.assertEqual(replies,[(True,'001234')])
    def test_legacy_fixed_pins_are_preserved_not_padded_or_auto_selected(self):
        for code in ('0000','1234'):
            with self.subTest(code=code):
                self.setUp();self.pair();replies=[]
                self.c.ask(DEVICE,'pin',reply=lambda *v:replies.append(v))
                self.assertEqual(replies,[])
                self.c.answer(OWNER,self.c.prompt['id'],True,code)
                self.assertEqual(replies,[(True,code)])
    def test_displayed_legacy_pin_requires_keyboard_entry_and_keeps_leading_zero(self):
        self.pair();self.c.ask(DEVICE,'display','001234')
        self.assertEqual(self.c.status(OWNER)['prompt']['code'],'001234')
        self.assertIsNone(self.c.reply)
        self.assertNotIn(('trust',DEVICE),self.backend.calls)
    def test_pin_cannot_include_control_characters(self):
        self.pair();self.c.ask(DEVICE,'pin',reply=lambda *_:None)
        for code in ('','a\n','a\0','x'*17):
            with self.assertRaises(ValueError):self.c.answer(OWNER,self.c.prompt['id'],True,code)
    def test_classic_and_ble_hid_trusted_after_success_only(self):
        for uuid in HID_UUIDS:
            with self.subTest(uuid=uuid):
                self.setUp();self.pair();self.assertNotIn(('trust',DEVICE),self.backend.calls)
                self.resolve(uuid)
                self.assertTrue(self.backend.rows[DEVICE]['Trusted'])
                self.assertEqual(self.c.operation['state'],'connecting')
                self.backend.connect_reply();self.assertEqual(self.c.operation['state'],'connected')
                self.assertFalse(self.c.owner)
    def test_non_input_pairing_removed_never_trusted(self):
        self.pair();self.resolve('00001116-0000-1000-8000-00805f9b34fb')
        self.assertIn(('forget',DEVICE),self.backend.calls)
        self.assertNotIn(('trust',DEVICE),self.backend.calls)
        self.assertEqual(self.c.operation['state'],'failed')
    def test_missing_services_and_trust_failure_have_distinct_safe_errors(self):
        self.pair();self.resolve('00001116-0000-1000-8000-00805f9b34fb')
        self.assertEqual(self.c.operation['reason'],'input_services_missing')
        self.setUp();self.pair()
        def fail(device):raise ValueError('secret PIN 123456')
        self.backend.trust=fail;self.resolve()
        self.assertEqual(self.c.operation['reason'],'trust_failed')
        self.assertNotIn('secret PIN',str(self.c.status(OWNER)))

    def test_page_cleanup_after_pair_does_not_invalidate_connection_result(self):
        self.pair();self.resolve();self.assertEqual(self.c.operation['state'],'connecting')
        ticket=self.c.generation;self.c.cancel(OWNER)
        self.assertEqual(self.c.generation,ticket)
        self.backend.connect_reply();self.assertEqual(self.c.operation['state'],'connected')
    def test_bluez_dismisses_displayed_code_without_aborting_pair(self):
        self.pair();self.c.ask(DEVICE,'display','001234')
        ticket=self.c.generation;self.c.dismiss_prompt()
        self.assertEqual(self.c.generation,ticket);self.assertEqual(self.c.selected,DEVICE)
        self.assertEqual(self.c.owner,OWNER);self.assertIsNone(self.c.prompt)
        self.assertNotIn(('cancel',DEVICE),self.backend.calls)
        self.resolve();self.assertIn(('trust',DEVICE),self.backend.calls)
    def test_temporary_pairing_without_bond_is_not_saved_or_connected(self):
        self.pair();self.backend.rows[DEVICE].update(Paired=True,Bonded=False,UUIDs=list(HID_UUIDS))
        self.backend.pair_reply()
        self.assertEqual(self.c.operation['reason'],'bond_missing')
        self.assertNotIn(('trust',DEVICE),self.backend.calls)
        self.assertNotIn(('connect',DEVICE),self.backend.calls)
        self.assertIn(('end-bonding',None),self.backend.calls)
    def test_link_success_waits_for_actual_input_device(self):
        self.backend.rows[DEVICE].update(Paired=True,Bonded=True,UUIDs=list(HID_UUIDS))
        self.c.connect(OWNER,DEVICE);self.backend.rows[DEVICE]['InputReady']=False
        self.backend.connect_reply()
        self.assertEqual(self.c.operation['state'],'connecting')
        row=next(d for d in self.c.status(OWNER)['devices'] if d['id']==DEVICE)
        self.assertTrue(row['link_connected']);self.assertFalse(row['connected'])
        self.backend.rows[DEVICE]['InputReady']=True;self.c.tick()
        self.assertEqual(self.c.operation['state'],'connected')
    def test_no_input_node_times_out_even_after_link_success(self):
        self.backend.rows[DEVICE].update(Paired=True,Bonded=True,UUIDs=list(HID_UUIDS))
        self.c.connect(OWNER,DEVICE);self.backend.rows[DEVICE]['InputReady']=False;self.backend.connect_reply()
        self.now=31;self.c.tick()
        self.assertEqual(self.c.operation['reason'],'input_not_ready')
    def test_reconnect_requires_a_persistent_bond(self):
        self.backend.rows[DEVICE].update(Paired=True,Bonded=False,UUIDs=list(HID_UUIDS))
        with self.assertRaises(ValueError):self.c.connect(OWNER,DEVICE)
    def test_late_success_after_cancel_never_trusted(self):
        self.pair();self.c.cancel(OWNER);self.resolve()
        self.assertNotIn(('trust',DEVICE),self.backend.calls)
        self.assertNotIn(('connect',DEVICE),self.backend.calls)
    def test_expired_pair_reply_never_trusted(self):
        self.pair();self.now=21;self.resolve()
        self.assertNotIn(('trust',DEVICE),self.backend.calls)
    def test_pair_error_closes_window_and_redacts_backend_error(self):
        self.pair();self.backend.pair_reply(ValueError('secret PIN 123456'))
        self.assertFalse(self.c.owner)
        self.assertEqual(self.c.operation['state'],'failed')
        self.assertNotIn('secret PIN',str(self.c.status(OWNER)))
    def test_authentication_error_has_safe_specific_reason(self):
        class Error(ValueError):
            def get_dbus_name(self):return 'org.bluez.Error.AuthenticationFailed'
        self.pair();self.backend.pair_reply(Error('secret PIN 123456'))
        self.assertEqual(self.c.operation['reason'],'authentication_failed')
        self.assertIn('Enter',self.c.operation['message'])
        self.assertNotIn('secret PIN',str(self.c.status(OWNER)))
        self.assertNotIn('123456',self.c.operation['message'])
    def test_only_paired_inputs_can_reconnect_or_be_forgotten(self):
        for action in ('connect','disconnect','forget'):
            with self.assertRaises(ValueError):self.c.dispatch(dict(op=action,owner=OWNER,device=DEVICE))
        self.backend.rows[DEVICE].update(Paired=True,UUIDs=['non-hid'])
        self.assertEqual(self.c.status(OWNER)['devices'][0]['id'],SECOND)
        with self.assertRaises(ValueError):self.c.device_action(OWNER,DEVICE,'forget')
    def test_existing_bonds_cannot_be_overwritten_by_pair(self):
        self.backend.rows[DEVICE]['Paired']=True;self.scan()
        with self.assertRaises(ValueError):self.c.pair(OWNER,DEVICE)
    def test_connect_timeout_ignores_late_success(self):
        self.backend.rows[DEVICE].update(Paired=True,UUIDs=list(HID_UUIDS))
        self.c.connect(OWNER,DEVICE);self.now=31;self.c.tick();self.backend.connect_reply()
        self.assertEqual(self.c.operation['state'],'failed')
        self.assertIn(('disconnect',DEVICE),self.backend.calls)
    def test_device_object_paths_and_invalid_owner_cannot_be_injected(self):
        self.scan()
        for device in ('/org/bluez/hci0/dev_12_34','hci0_123456789ABC;id','../hci0_123456789ABC'):
            with self.assertRaises(ValueError):self.c.pair(OWNER,device)
        with self.assertRaises(PermissionError):self.c.dispatch(dict(op='scan',owner='wlanpi',adapter='hci0'))
    def test_display_passkey_progress_does_not_require_approval(self):
        self.pair();self.c.ask(DEVICE,'display','123456',entered=1)
        self.c.ask(DEVICE,'display','123456',entered=4)
        self.assertEqual(self.c.prompt['entered'],4)
        self.assertIsNone(self.c.reply)

    def test_template_identity_is_stable_and_unique_per_sensor(self):
        one=address_for('a'*32);two=address_for('b'*32)
        self.assertEqual(one,address_for('a'*32));self.assertNotEqual(one,two)
        self.assertTrue(one.startswith('02:'))
        for board in ('raspberry-pi-4','raspberry-pi-5','raspberry-pi-cm4','wlanpi-pro','wlanpi-go'):
            for template in ('AA:AA:AA:AA:AA:AA','43:45:C0:00:1F:AC'):
                self.assertEqual(replacement(board,'hci_uart_bcm',template,'a'*32,[]),one)

    def test_real_addresses_usb_adapters_and_other_boards_are_preserved(self):
        self.assertIsNone(replacement('raspberry-pi-5','hci_uart_bcm','DC:A6:32:12:34:56','a'*32,[]))
        self.assertIsNone(replacement('raspberry-pi-5','btusb','AA:AA:AA:AA:AA:AA','a'*32,[]))
        self.assertIsNone(replacement('nanopi-zero2','hci_uart_bcm','AA:AA:AA:AA:AA:AA','a'*32,[]))

    def test_service_gating_and_cm4_firmware_install(self):
        runtime=Path(__file__).resolve().parents[1]/'packaging/unified/runtime'
        unit=(runtime/'wc-bluetooth.service').read_text()
        self.assertIn('ConditionPathExistsGlob=/sys/class/bluetooth/hci*',unit)
        self.assertIn('ConditionPathExists=!/data/settings/bluetooth-disabled',unit)
        self.assertIn('Restart=on-failure',unit)
        self.assertNotIn('Restart=always',unit)
        identity_unit=(runtime/'wc-bluetooth-identity.service').read_text()
        self.assertIn('ConditionPathExistsGlob=/sys/class/bluetooth/hci*',identity_unit)
        self.assertIn('ConditionPathExists=!/data/settings/bluetooth-disabled',identity_unit)
        udev=(runtime/'90-wc-bluetooth.rules').read_text()
        self.assertIn('SUBSYSTEM=="bluetooth"',udev)
        self.assertIn('KERNEL=="hci[0-9]*"',udev)
        self.assertIn('wc-bluetooth.service',udev)

    def test_template_identity_with_existing_bond_records_requires_migration(self):
        with self.assertRaisesRegex(ValueError,'migration'):
            replacement('raspberry-pi-5','hci_uart_bcm','AA:AA:AA:AA:AA:AA','a'*32,['existing/info'])

    def test_controller_initialization_and_reconfiguration_can_temporarily_remove_index(self):
        with patch('wc_bluetooth_identity.run',side_effect=['','addr 43:45:C0:00:1F:AC','addr 02:12:34:56:78:90']), patch('wc_bluetooth_identity.time.sleep'):
            self.assertEqual(read_address('hci0','02:12:34:56:78:90'),'02:12:34:56:78:90')

    def test_missing_controller_address_has_a_bounded_wait(self):
        with patch('wc_bluetooth_identity.run',return_value=''), patch('wc_bluetooth_identity.time.monotonic',side_effect=[0,9]):
            with self.assertRaisesRegex(ValueError,'unavailable'):
                read_address('hci0')


if __name__=='__main__':unittest.main()
