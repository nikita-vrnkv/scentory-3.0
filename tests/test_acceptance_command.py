"""The documented command refuses foreign data and produces observable case evidence."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class AcceptanceCommandTests(unittest.TestCase):
    def test_foreign_database_is_refused_without_touching_it(self):
        with tempfile.TemporaryDirectory() as directory:
            foreign = Path(directory) / 'store.sqlite3'
            foreign.write_bytes(b'preserve unrelated data')
            result = subprocess.run(['powershell', '-NoProfile', '-File',
                'tools/stock-acceptance.ps1', '-LabDatabase', str(foreign), '-Reset'],
                capture_output=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(foreign.read_bytes(), b'preserve unrelated data')

    def test_invalid_scenario_has_nonzero_exit(self):
        # Unknown scenario is rejected before preparing any database.
        result = subprocess.run([sys.executable, 'tests/stock_acceptance.py',
            '--lab-database', 'data/scentory-v2.sqlite3', '--scenarios', '99'],
            capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'error', result.stderr.lower())

    def test_report_contract_contains_expected_actual_and_case_status(self):
        # A public CLI smoke uses a fresh directory, real signed HTTP and real SQLite.
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, 'tests/stock_acceptance.py',
                '--contract-smoke', directory], capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
            report = json.loads((Path(directory) / 'report.json').read_text(encoding='utf-8'))
            case = report['scenarios'][0]
            self.assertEqual((case['scenario'], case['status']), ('4', 'PASS'))
            self.assertIn('expected', case)
            self.assertIn('actual', case)
            self.assertEqual(case['actual']['balances']['11'], [3, 0, 3])
            self.assertEqual(case['actual']['orders'], [])

    def test_real_case_preparation_failure_is_reported_and_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as directory:
            occupied = Path(directory) / 'acceptance-contract-smoke' / 'case-4-default-1' / 'recovery-lab'
            occupied.mkdir(parents=True)
            sentinel = occupied / 'foreign.txt'
            sentinel.write_text('do not overwrite', encoding='utf-8')
            result = subprocess.run([sys.executable, 'tests/stock_acceptance.py',
                '--contract-smoke', directory], capture_output=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)
            report = json.loads((Path(directory) / 'report.json').read_text(encoding='utf-8'))
            self.assertEqual(report['scenarios'][0]['status'], 'FAIL')
            self.assertIn('FileExistsError', report['scenarios'][0]['error'])
            self.assertEqual(sentinel.read_text(encoding='utf-8'), 'do not overwrite')
