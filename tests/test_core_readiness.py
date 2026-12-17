import unittest
from unittest.mock import Mock, patch

from fat_fish_management.components import communication_health
from fat_fish_management.manage import wait_core_health


class CoreReadinessTests(unittest.TestCase):
    def test_memory_gate_independent_of_transport(self):
        for state in ('disabled','ready','starting','unavailable',None,'invalid'):
            record=dict(connected=True,core_loaded=True,memory_status=state)
            result=communication_health(record)
            self.assertTrue(result['onebot']['connected'])
            self.assertEqual(result['core_ready'],state in ('ready','disabled'))
            self.assertFalse(communication_health(dict(record,core_loaded=False))['core_ready'])

    @patch('fat_fish_management.manage.time.sleep')
    @patch('fat_fish_management.connection_health.read_connection')
    def test_wait_for_memory(self,read,sleep):
        read.side_effect=[dict(core_loaded=True,memory_status=s) for s in ('starting','unavailable','ready')]
        self.assertTrue(wait_core_health(None,Mock())['core_ready'])
        self.assertEqual(sleep.call_count,2)

    @patch('fat_fish_management.connection_health.read_connection',return_value={'core_loaded':True})
    def test_unknown_not_ready_after_deadline(self,read):
        self.assertFalse(wait_core_health(None,Mock(),timeout=0)['core_ready'])
