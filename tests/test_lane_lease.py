import base64
import datetime as dt
import json
import unittest
from unittest.mock import patch

import lane_lease
from five_minute_handoff import HandoffError, LANES

SLOT='2026-12-10T00:10:00Z'
NOW=dt.datetime(2026,12,10,0,10,tzinfo=dt.timezone.utc)


class LeaseTests(unittest.TestCase):
    def test_uncertain_write_is_accepted_only_after_exact_readback(self):
        saved={}
        calls=[]
        def contents(lane,method='GET',payload=None):
            calls.append((lane,method))
            if method=='PUT':
                saved[lane]=payload['content']
                raise TimeoutError('response lost after durable commit')
            return {'content':saved[lane],'sha':'blob'} if lane in saved else None
        with patch.object(lane_lease,'contents',side_effect=contents):
            self.assertEqual(lane_lease.reserve({'workflow_runs':[]},SLOT,'1',NOW),'main')
            self.assertEqual(lane_lease.reserve({'workflow_runs':[]},SLOT,'1',NOW),'main')
        self.assertEqual(sum(method=='PUT' for _,method in calls),1)

    def test_failed_write_without_matching_claim_stops_dispatch(self):
        def contents(lane,method='GET',payload=None):
            if method=='PUT':raise TimeoutError('never committed')
            return None
        with patch.object(lane_lease,'contents',side_effect=contents),self.assertRaises(TimeoutError):
            lane_lease.reserve({'workflow_runs':[]},SLOT,'1',NOW)

    def test_durable_claims_hold_all_lanes_even_before_actions_visibility(self):
        def previous(lane):
            return dict(lane=lane,slot_utc='2026-12-10T00:05:00Z',dispatcher_run_id='old'),'blob'
        with patch.object(lane_lease,'saved',side_effect=previous),self.assertRaises(HandoffError):
            lane_lease.reserve({'workflow_runs':[]},SLOT,'1',NOW)

    def test_same_slot_owned_by_another_dispatcher_is_not_reclaimed(self):
        with patch.object(lane_lease,'saved',return_value=(dict(slot_utc=SLOT,dispatcher_run_id='other'),'blob')):
            with self.assertRaises(HandoffError):
                lane_lease.reserve({'workflow_runs':[]},SLOT,'new',NOW)


if __name__=='__main__':unittest.main()
