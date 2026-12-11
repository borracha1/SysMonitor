"""Unit and HTTP security tests for firewall_manager.py and DiskEtwServer /firewall."""
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
import urllib.request

from disk_etw import DiskEtwServer
from firewall_manager import (
    FirewallManager,
    RULE_PREFIX,
    aggregate_raw_rules,
    assess_target_risk,
    build_netsh_commands,
    execute_firewall_op_elevated,
    index_rules_for_ui,
    post_helper_firewall,
    row_firewall_status,
    run_firewall_cli_apply,
    validate_block_ip,
    validate_block_program,
    validate_rule_name,
)


class _DummyCollector:
    def start(self):
        return True

    def stop(self):
        return None

    def snapshot(self):
        return {'by_disk': {}, 'top': [], 'boot_id': 'b1', 'entries': []}


class FirewallValidationAndBuildersTests(unittest.TestCase):
    def test_validate_block_ip_accepts_v4_v6_and_rejects_dangerous_inputs(self):
        self.assertEqual(validate_block_ip('1.2.3.4'), ('1.2.3.4', 'ipv4'))
        self.assertEqual(validate_block_ip('[2606:4700:4700::1111]'), ('2606:4700:4700::1111', 'ipv6'))
        self.assertEqual(validate_block_ip('::ffff:8.8.4.4'), ('8.8.4.4', 'ipv4'))

        for bad in ('', 'any', '*', '0.0.0.0', '::', '1.2.3.0/24', '1.2.3.4,5.6.7.8',
                    '224.0.0.1', '1.2.3.4 & calc.exe', 'not-an-ip'):
            with self.assertRaises(ValueError, msg=f'Should reject {bad!r}'):
                validate_block_ip(bad)

    def test_validate_block_program_strict_exe_path(self):
        self.assertEqual(
            validate_block_program(r'C:\Program Files\App\demo.exe', require_exists=False),
            r'C:\Program Files\App\demo.exe',
        )
        for bad in ('', 'chrome.exe', r'C:\Windows\notepad.bat', r'C:\app\"evil".exe',
                    r'C:\app\a.exe & calc', 'C:\\app\\a.exe\ncalc', 'C:\\' + 'a' * 270 + '.exe'):
            with self.assertRaises(ValueError, msg=f'Should reject {bad!r}'):
                validate_block_program(bad, require_exists=False)

    def test_validate_rule_name_only_allows_sysmonitor_prefix(self):
        self.assertEqual(
            validate_rule_name('SysMonitor Block IP 1.2.3.4 [OUT]'),
            'SysMonitor Block IP 1.2.3.4 [OUT]',
        )
        for bad in ('', 'Windows Defender Rule', 'Core Networking - DNS', 'SysMonitor Block IP "1.2.3.4"'):
            with self.assertRaises(ValueError):
                validate_rule_name(bad)

    def test_assess_target_risk_flags_system_procs_lan_loopback_and_dns(self):
        self.assertTrue(assess_target_risk('app', r'C:\Windows\System32\svchost.exe')[0])
        self.assertTrue(assess_target_risk('app', r'C:\Program Files\SysMonitor\app\SysMonitor.exe')[0])
        self.assertFalse(assess_target_risk('app', r'C:\Games\example_game.exe')[0])
        self.assertTrue(assess_target_risk('ip', '127.0.0.1')[0])
        self.assertTrue(assess_target_risk('ip', '192.168.1.1')[0])
        self.assertTrue(assess_target_risk('ip', '8.8.8.8')[0])
        self.assertFalse(assess_target_risk('ip', '93.184.216.34')[0])

    def test_build_netsh_commands_for_all_ops(self):
        cmds_ip = build_netsh_commands('block_ip', {'ip': '203.0.113.55', 'enabled': True})
        self.assertEqual(len(cmds_ip), 4)
        self.assertTrue(cmds_ip[0][1])  # pre-delete ignores missing rule
        self.assertFalse(cmds_ip[2][1])
        self.assertIn('remoteip=203.0.113.55', cmds_ip[2][0])
        self.assertIn('dir=out', cmds_ip[2][0])
        self.assertIn('dir=in', cmds_ip[3][0])

        cmds_app = build_netsh_commands(
            'block_app', {'program': r'C:\Tools\demo.exe', 'enabled': True}, require_exists=False,
        )
        self.assertEqual(len(cmds_app), 4)
        self.assertIn(r'program=C:\Tools\demo.exe', cmds_app[2][0])

        cmds_dis = build_netsh_commands('set_enabled', {
            'rule_names': ['SysMonitor Block IP 203.0.113.55 [OUT]', 'SysMonitor Block IP 203.0.113.55 [IN]'],
            'enabled': False,
        })
        self.assertEqual(len(cmds_dis), 2)
        self.assertIn('enable=no', cmds_dis[0][0])

        cmds_del = build_netsh_commands('delete', {
            'rule_names': ['SysMonitor Block IP 203.0.113.55 [OUT]'],
        })
        self.assertEqual(len(cmds_del), 1)
        self.assertIn('delete', cmds_del[0][0])

    def test_bug_2026_12_10_netsh_descriptions_and_names_forbid_firewall_delimiters(self):
        """Regression: Windows Firewall rejects `|` (registry delimiter) in description/name."""
        ip_cmds = build_netsh_commands('block_ip', {'ip': '203.0.113.55', 'enabled': True})
        v6_cmds = build_netsh_commands('block_ip', {'ip': '2606:4700:4700::1111', 'enabled': True})
        app_cmds = build_netsh_commands(
            'block_app', {'program': r'C:\Program Files\App\demo.exe', 'enabled': True}, require_exists=False,
        )
        for cmds in (ip_cmds, v6_cmds, app_cmds):
            for argv, ignore_err in cmds:
                if ignore_err:
                    continue
                for arg in argv:
                    if arg.startswith('description='):
                        val = arg[len('description='):]
                        self.assertNotIn('|', val, f'Pipe breaks netsh description: {val!r}')
                        self.assertNotIn('=', val, f'Equals not allowed in description: {val!r}')
                        self.assertLessEqual(len(val), 255)
                    elif arg.startswith('name='):
                        val = arg[len('name='):]
                        self.assertNotIn('|', val)
                        self.assertNotIn('=', val)

        # Confirm round-trip aggregation with the new clean descriptions
        out_ip, in_ip, desc_ip = (
            [a[5:] for a in ip_cmds[2][0] if a.startswith('name=')][0],
            [a[5:] for a in ip_cmds[3][0] if a.startswith('name=')][0],
            [a[12:] for a in ip_cmds[2][0] if a.startswith('description=')][0],
        )
        out_app, _in_app, desc_app = (
            [a[5:] for a in app_cmds[2][0] if a.startswith('name=')][0],
            [a[5:] for a in app_cmds[3][0] if a.startswith('name=')][0],
            [a[12:] for a in app_cmds[2][0] if a.startswith('description=')][0],
        )
        agg = aggregate_raw_rules([
            {'name': out_ip, 'enabled': True, 'direction': 2, 'action': 0,
             'remote_addresses': '203.0.113.55/255.255.255.255', 'application_name': '', 'description': desc_ip},
            {'name': in_ip, 'enabled': True, 'direction': 1, 'action': 0,
             'remote_addresses': '203.0.113.55/255.255.255.255', 'application_name': '', 'description': desc_ip},
            {'name': out_app, 'enabled': True, 'direction': 2, 'action': 0,
             'remote_addresses': '*', 'application_name': r'C:\Program Files\App\demo.exe', 'description': desc_app},
        ])
        self.assertEqual(len(agg), 2)
        self.assertEqual({r['id'] for r in agg}, {'ip:203.0.113.55', r'app:c:\program files\app\demo.exe'})

    def test_aggregate_rules_and_row_status_matching(self):
        raw = [
            {
                'name': 'Unrelated Windows Rule', 'enabled': True, 'direction': 2, 'action': 0,
                'remote_addresses': '1.2.3.4', 'application_name': '', 'description': '',
            },
            {
                'name': f'{RULE_PREFIX}IP 203.0.113.10 [OUT]', 'enabled': True, 'direction': 2, 'action': 0,
                'remote_addresses': '203.0.113.10/255.255.255.255', 'application_name': '',
                'description': 'sysmonitor|v=1|kind=ip|target=203.0.113.10',
            },
            {
                'name': f'{RULE_PREFIX}IP 203.0.113.10 [IN]', 'enabled': True, 'direction': 1, 'action': 0,
                'remote_addresses': '203.0.113.10/255.255.255.255', 'application_name': '',
                'description': 'sysmonitor|v=1|kind=ip|target=203.0.113.10',
            },
            {
                'name': f'{RULE_PREFIX}App demo.exe [deadbeef] [OUT]', 'enabled': False, 'direction': 2, 'action': 0,
                'remote_addresses': '*', 'application_name': r'C:\Apps\demo.exe',
                'description': r'sysmonitor|v=1|kind=app|name=demo.exe|target=C:\Apps\demo.exe',
            },
        ]
        rules = aggregate_raw_rules(raw)
        self.assertEqual(len(rules), 2)
        by_ip, by_app_path, by_app_name = index_rules_for_ui(rules)

        st1, lbl1, _, _ = row_firewall_status({'ip': '203.0.113.10', 'procs': ['other.exe']}, by_ip, by_app_path, by_app_name)
        self.assertEqual((st1, lbl1), ('blocked', '⛔ IP'))

        st2, lbl2, _, _ = row_firewall_status(
            {'ip': '198.51.100.2', 'procs': ['demo.exe'], 'proc_paths': {'demo.exe': r'C:\Apps\demo.exe'}},
            by_ip, by_app_path, by_app_name,
        )
        self.assertEqual((st2, lbl2), ('disabled', '⏸ Desab.'))

        st3, lbl3, _, _ = row_firewall_status({'ip': '198.51.100.99', 'procs': ['clean.exe']}, by_ip, by_app_path, by_app_name)
        self.assertEqual((st3, lbl3), ('none', '--'))

    def test_execute_firewall_op_elevated_and_cli_apply(self):
        seen = []

        def fake_runner(argv):
            seen.append(argv)
            if 'delete' in argv:
                return 1, '', 'No rules match'  # Ignored during idempotent pre-cleanup
            return 0, 'Ok.', ''

        res = execute_firewall_op_elevated('block_ip', {'ip': '203.0.113.77', 'enabled': True}, runner=fake_runner)
        self.assertTrue(res['ok'])
        self.assertEqual(len(seen), 4)

        with tempfile.TemporaryDirectory() as tmp:
            req_p = Path(tmp) / 'req.json'
            res_p = Path(tmp) / 'res.json'
            req_p.write_text(json.dumps({'op': 'delete', 'payload': {'rule_names': ['Foreign Rule']}}), encoding='utf-8')
            rc = run_firewall_cli_apply(str(req_p), str(res_p))
            self.assertEqual(rc, 1)
            out = json.loads(res_p.read_text(encoding='utf-8'))
            self.assertFalse(out['ok'])
            self.assertIn('SysMonitor', out['error'])


class FirewallHelperHttpSecurityTests(unittest.TestCase):
    def test_firewall_endpoint_requires_token_and_blocks_csrf_and_dns_rebinding(self):
        calls = []

        def fake_exec(op, payload):
            calls.append((op, payload))
            return {'ok': True, 'op': op}

        with tempfile.TemporaryDirectory() as tmp:
            tok_path = Path(tmp) / 'helper-fw.token'
            srv = DiskEtwServer(
                collector=_DummyCollector(),
                net_collector=_DummyCollector(),
                port=0,
                fw_executor=fake_exec,
                fw_token_path=tok_path,
            )
            srv.start()
            try:
                url = f'http://127.0.0.1:{srv.port}/firewall'
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                token = tok_path.read_text(encoding='utf-8').strip()
                self.assertGreaterEqual(len(token), 32)

                # 1. Missing token -> 401
                req_no_tok = urllib.request.Request(
                    url, data=b'{"op":"block_ip","payload":{"ip":"203.0.113.1"}}',
                    method='POST', headers={'Content-Type': 'application/json'},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(req_no_tok, timeout=2)
                self.assertEqual(ctx.exception.code, 401)

                # 2. Browser Origin header (CSRF) -> 403 even with valid token
                req_csrf = urllib.request.Request(
                    url, data=b'{"op":"block_ip","payload":{"ip":"203.0.113.1"}}',
                    method='POST', headers={
                        'Content-Type': 'application/json',
                        'X-SysMonitor-Token': token,
                        'Origin': 'https://evil.example',
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(req_csrf, timeout=2)
                self.assertEqual(ctx.exception.code, 403)

                # 3. Spoofed Host header (DNS rebinding) -> 403
                req_rebind = urllib.request.Request(
                    url, data=b'{"op":"block_ip","payload":{"ip":"203.0.113.1"}}',
                    method='POST', headers={
                        'Content-Type': 'application/json',
                        'X-SysMonitor-Token': token,
                        'Host': f'evil.example:{srv.port}',
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(req_rebind, timeout=2)
                self.assertEqual(ctx.exception.code, 403)
                self.assertEqual(calls, [])

                # 4. Valid client call -> 200 OK
                handled, resp = post_helper_firewall(
                    'block_ip', {'ip': '203.0.113.1'}, url=url, token_path=tok_path, timeout=2,
                )
                self.assertTrue(handled)
                self.assertTrue(resp['ok'])
                self.assertEqual(calls, [('block_ip', {'ip': '203.0.113.1'})])
            finally:
                srv.stop()
            # Token file must be removed cleanly on shutdown.
            self.assertFalse(tok_path.exists())

    def test_manager_falls_back_to_uac_when_helper_unavailable(self):
        uac_calls = []
        rules_state = []

        def fake_helper_post(op, payload, **_kw):
            return False, {'ok': False, 'error': 'offline'}

        def fake_uac(op, payload):
            uac_calls.append((op, payload))
            if op == 'block_ip':
                rules_state.append({
                    'id': f"ip:{payload['ip']}", 'kind': 'ip', 'target': payload['ip'],
                    'display': payload['ip'], 'enabled': True,
                    'rule_names': [f"{RULE_PREFIX}IP {payload['ip']} [OUT]", f"{RULE_PREFIX}IP {payload['ip']} [IN]"],
                })
            elif op == 'set_enabled':
                for r in rules_state:
                    r['enabled'] = bool(payload['enabled'])
            return {'ok': True}

        mgr = FirewallManager(
            helper_post=fake_helper_post,
            uac_apply=fake_uac,
            rule_lister=lambda: list(rules_state),
        )
        res = mgr.block_ip('203.0.113.9')
        self.assertTrue(res['ok'])
        self.assertEqual(len(mgr.rules()), 1)
        self.assertTrue(mgr.rules()[0]['enabled'])

        res2 = mgr.set_rule_enabled(mgr.rules()[0], False)
        self.assertTrue(res2['ok'])
        self.assertFalse(mgr.rules()[0]['enabled'])
        self.assertEqual([c[0] for c in uac_calls], ['block_ip', 'set_enabled'])


if __name__ == '__main__':
    unittest.main()
