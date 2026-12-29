import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from voicebot.db import Database
from voicebot.money import MoneySettings, MoneyError, to_atoms
from voicebot.paid_store import BudgetLimits
from voicebot.provider_costs import GenerationCost, generation_cost
from voicebot.stt_routerai import RouterAITranscriber, ProviderCallError
from voicebot.tariffs import Estimate


class ProviderCostTests(unittest.IsolatedAsyncioTestCase):
    async def test_decimal_json_and_generation_id_preserve_exact_cost(self):
        requests=[]
        async def handle(request):
            requests.append(request)
            return httpx.Response(200,content=b'{"text":"synthetic","usage":{"cost":0.000000000000123456789,"seconds":2}}',headers={'X-Generation-Id':'gen_synthetic'})
        original=httpx.AsyncClient
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'audio.ogg';p.write_bytes(b'synthetic')
            with patch('httpx.AsyncClient',side_effect=lambda **kw:original(transport=httpx.MockTransport(handle),**kw)):
                before=AsyncMock()
                result=await RouterAITranscriber('TEST_ONLY').transcribe(p,model='synthetic/asr',audio_format='ogg',before_send=before)
        before.assert_awaited_once()
        self.assertEqual(result.cost,Decimal('0.000000000000123456789'))
        self.assertEqual(result.generation_id,'gen_synthetic')
        self.assertEqual(result.duration_seconds,2)
        self.assertEqual(len(requests),1)

    async def test_metadata_retry_is_bounded_and_never_posts_audio(self):
        requests=[]
        def handle(request):
            requests.append(request)
            if len(requests)==1:return httpx.Response(404)
            return httpx.Response(200,content=b'{"data":{"id":"gen_synthetic","model":"synthetic/asr","total_cost":0.000000000001}}')
        original=httpx.AsyncClient
        with patch('httpx.AsyncClient',side_effect=lambda **kw:original(transport=httpx.MockTransport(handle),**kw)):
            result=await generation_cost('TEST_ONLY','https://routerai.ru/api/v1','gen_synthetic','synthetic/asr')
        self.assertEqual(result,GenerationCost('verified',Decimal('0.000000000001')))
        self.assertEqual(len(requests),2)
        self.assertTrue(all(r.method=='GET' and r.url.path=='/api/v1/generation' for r in requests))

    async def test_wrong_generation_identity_and_model_rejected(self):
        original=httpx.AsyncClient
        for key in ('id','model'):
            payload={'data':{'id':'gen_synthetic','model':'synthetic/asr','total_cost':'0.1'}}
            payload['data'][key]='other'
            with self.subTest(key=key),patch('httpx.AsyncClient',side_effect=lambda **kw:original(transport=httpx.MockTransport(lambda r:httpx.Response(200,json=payload)),**kw)):
                self.assertEqual((await generation_cost('TEST_ONLY','https://routerai.ru/api/v1','gen_synthetic','synthetic/asr')).status,'mismatch')

    async def test_pre_send_refusal_makes_no_http_request(self):
        calls=[];original=httpx.AsyncClient
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'audio.ogg';p.write_bytes(b'synthetic')
            with patch('httpx.AsyncClient',side_effect=lambda **kw:original(transport=httpx.MockTransport(lambda r:calls.append(r) or httpx.Response(500)),**kw)):
                with self.assertRaises(ProviderCallError) as caught:
                    await RouterAITranscriber('TEST_ONLY').transcribe(p,model='synthetic/asr',audio_format='ogg',before_send=AsyncMock(side_effect=MoneyError('synthetic refusal')))
        self.assertFalse(caught.exception.sent)
        self.assertEqual(calls,[])


class FinancialTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=Database(Path(self.tmp.name)/'synthetic.sqlite3',MoneySettings(global_daily_rub='10'))
        await self.db.open();await self.db.upsert_config_admins({1})
        self.quote=lambda:Estimate('available',max_rub=Decimal('1'),snapshot_id='sha256:synthetic',checked_at=datetime.now(timezone.utc))
        self.limits=BudgetLimits(100,100,120,120,120,20)

    async def asyncTearDown(self):
        await self.db.close();self.tmp.cleanup()

    async def reserve(self, key='file', *, user=1,chat=1,auto=False,alias='asr',provider='synthetic/asr'):
        job=await self.db.create_job(chat,user,1,key,key,alias,provider)
        reason=await self.db.reserve_financial_call(quote=self.quote,provider_model=provider,job_id=job,
                    chat_id=chat,user_id=user,private=chat>0,file_unique_id=key,model_alias=alias,seconds=2,
                    limits=self.limits,require_auto=auto,auto_default_model='asr')
        return job,reason

    async def response(self, job, cost='0.1', generation=GenerationCost('unavailable')):
        await self.db.mark_financial_sending(job,self.quote,True)
        await self.db.record_financial_response(job,SimpleNamespace(text='synthetic',cost=Decimal(cost) if cost is not None else None,duration_seconds=2,generation_id='gen_synthetic'))
        await self.db.finalize_financial_response(job,generation)

    async def call_row(self, job):
        return dict(await (await self.db.db.execute('SELECT * FROM financial_calls WHERE job_id=?',(job,))).fetchone())

    async def test_exact_charge_and_repeated_finalization_only_once(self):
        job,reason=await self.reserve();self.assertIsNone(reason)
        await self.response(job,'0.0000000000001')
        await self.db.finalize_financial_response(job)
        b=await self.db.money_balance('user',1)
        self.assertEqual(b['free_atoms'],to_atoms('1000')-1)
        self.assertEqual(b['held_atoms'],0)
        row=await self.call_row(job)
        self.assertEqual((row['state'],row['final_rub']),('settled','0.0000000000001'))

    async def test_missing_usage_can_settle_from_verified_generation(self):
        job,_=await self.reserve()
        await self.response(job,None,GenerationCost('verified',Decimal('0.3')))
        self.assertEqual((await self.call_row(job))['final_rub'],'0.3')

    async def test_saved_generation_can_reconcile_unknown_without_resending_audio(self):
        job,_=await self.reserve()
        await self.response(job,None)
        client=SimpleNamespace(generation_cost=AsyncMock(return_value=GenerationCost('verified',Decimal('0.05'))),transcribe=AsyncMock())
        row=await self.db.reconcile_financial_call(job,client)
        self.assertEqual((row['state'],row['final_rub']),('settled','0.05'))
        client.transcribe.assert_not_awaited()
        client.generation_cost.assert_awaited_once_with('gen_synthetic','synthetic/asr')

    async def test_unknown_mismatch_and_overrun_hold_and_overrun_freezes_model(self):
        for key,usage,details,state in (
            ('unknown',None,GenerationCost('unavailable'),'unknown'),
            ('mismatch','0.1',GenerationCost('verified',Decimal('0.2')),'mismatch'),
            ('overrun','1.1',GenerationCost('verified',Decimal('1.1')),'overrun'),
        ):
            job,reason=await self.reserve(key);self.assertIsNone(reason)
            await self.response(job,usage,details)
            self.assertEqual((await self.call_row(job))['state'],state)
        b=await self.db.money_balance('user',1)
        self.assertEqual(b['held_atoms'],to_atoms('300'))
        self.assertGreaterEqual(b['free_atoms'],0)
        self.assertIn('приостановлена',(await self.reserve('frozen'))[1])
        await self.db.close();await self.db.open();await self.db.recover_paid_calls();await self.db.recover_financial_calls()
        self.assertEqual((await self.db.money_balance('user',1))['held_atoms'],to_atoms('300'))

    async def test_global_and_personal_limits_rollback_once_right_and_legacy_reserve(self):
        await self.db.ensure_group(-10,'Synthetic')
        req=await self.db.create_access_request('group',-10,'Synthetic',1,None,'synthetic',0)
        await self.db.decide_access_request(req.id,'approve_once',1)
        self.db.money_settings=MoneySettings(global_daily_rub='0')
        job,reason=await self.reserve(chat=-10)
        self.assertIn('общий',reason)
        self.assertEqual((await self.db.get_group(-10)).remaining_jobs,1)
        self.assertIsNone(await (await self.db.db.execute('SELECT 1 FROM paid_calls WHERE job_id=?',(job,))).fetchone())
        self.db.money_settings=MoneySettings(global_daily_rub='10')
        self.quote=lambda:Estimate('available',max_rub=Decimal('11'))
        job,reason=await self.reserve('expensive',chat=-10)
        self.assertIsNotNone(reason)
        self.assertEqual((await self.db.get_group(-10)).remaining_jobs,1)

    async def test_proven_not_sent_refunds_once_right_and_allows_retry(self):
        await self.db.ensure_group(-10,'Synthetic')
        req=await self.db.create_access_request('group',-10,'Synthetic',1,None,'synthetic',0)
        await self.db.decide_access_request(req.id,'approve_once',1)
        job,reason=await self.reserve(chat=-10);self.assertIsNone(reason)
        await self.db.mark_financial_sending(job,self.quote,True)
        self.assertFalse(await self.db.release_financial_not_sent(job))
        self.assertTrue(await self.db.release_financial_not_sent(job,proven_not_sent=True))
        self.assertEqual((await self.db.get_group(-10)).remaining_jobs,1)
        self.assertEqual((await self.db.money_balance('user',1))['held_atoms'],0)
        self.assertIsNone((await self.reserve(chat=-10))[1])

    async def test_actual_model_prevents_duplicate_across_aliases_and_cache_is_not_remapped(self):
        job,_=await self.reserve(alias='one')
        await self.response(job,'0')
        self.assertIsNotNone(await self.db.cached_transcript('file','two','synthetic/asr'))
        self.assertIsNone(await self.db.cached_transcript('file','one','synthetic/other'))
        self.assertIsNotNone((await self.reserve(alias='two'))[1])
        self.assertIsNone((await self.reserve(alias='one',provider='synthetic/other'))[1])

    async def test_manual_group_uses_user_auto_uses_group_even_if_user_has_no_funds(self):
        await self.db.ensure_group(-10,'Synthetic')
        req=await self.db.create_access_request('group',-10,'Synthetic',1,None,'synthetic',0)
        await self.db.decide_access_request(req.id,'approve_forever',1)
        await self.db.set_group_auto(-10,True)
        manual,reason=await self.reserve('manual',chat=-10);self.assertIsNone(reason)
        self.assertEqual((await self.call_row(manual))['kind'],'user')
        auto,reason=await self.reserve('auto',chat=-10,auto=True,user=None);self.assertIsNone(reason)
        self.assertEqual((await self.call_row(auto))['kind'],'group')
        self.assertIsNotNone((await self.reserve('anonymous',chat=-10,user=None))[1])

    async def test_auto_reservation_uses_config_default_only_without_group_model(self):
        await self.db.ensure_group(-10, 'Synthetic')
        req = await self.db.create_access_request('group', -10, 'Synthetic', 1, None, 'synthetic', 0)
        await self.db.decide_access_request(req.id, 'approve_forever', 1)
        await self.db.set_group_auto(-10, True)
        for group_model, stale_alias in ((None, 'other'), ('other', 'asr')):
            if group_model:
                await self.db.set_group_model(-10, group_model)
            job, reason = await self.reserve('same', chat=-10, auto=True, alias=stale_alias)
            self.assertIn('Модель группы', reason)
            self.assertIsNone(await self.db.financial_call(job))
        # A manual request keeps its chosen alias and only uses the personal account.
        job, reason = await self.reserve('same', chat=-10, alias='asr')
        self.assertIsNone(reason)
        self.assertEqual((await self.db.financial_call(job))['kind'], 'user')
        job, reason = await self.reserve('fresh', chat=-10, auto=True, alias='other')
        self.assertIsNone(reason)
        self.assertEqual((await self.db.financial_call(job))['kind'], 'group')

    async def test_revoke_or_price_growth_after_reserve_refuses_sending(self):
        job,_=await self.reserve()
        grown=lambda:Estimate('available',max_rub=Decimal('2'))
        with self.assertRaises(MoneyError):await self.db.mark_financial_sending(job,grown,True)
        await self.db.upsert_config_admins(set())
        with self.assertRaises(MoneyError):await self.db.mark_financial_sending(job,self.quote,True)
        self.assertTrue(await self.db.release_financial_not_sent(job))

    async def test_overrun_stops_other_pending_call_when_global_cap_is_exceeded(self):
        self.db.money_settings=MoneySettings(global_daily_rub='2')
        first,_=await self.reserve('first')
        second,_=await self.reserve('second',provider='synthetic/other')
        await self.response(first,'3')
        with self.assertRaises(MoneyError):await self.db.mark_financial_sending(second,self.quote,True)
        self.assertTrue(await self.db.release_financial_not_sent(second))

    async def test_concurrent_global_limit_and_same_actual_model_are_atomic(self):
        self.db.money_settings=MoneySettings(global_daily_rub='1')
        rows=await asyncio.gather(self.reserve('a'),self.reserve('b'))
        self.assertEqual(sum(reason is None for job,reason in rows),1)
        self.assertEqual((await self.db.money_balance('user',1))['held_atoms'],to_atoms('100'))

    async def test_empty_group_budget_keeps_auto_flag_manual_personal_still_works(self):
        self.db.money_settings=MoneySettings(group_monthly_bazariki='0',global_daily_rub='10')
        await self.db.ensure_group(-10,'Synthetic')
        req=await self.db.create_access_request('group',-10,'Synthetic',1,None,'synthetic',0)
        await self.db.decide_access_request(req.id,'approve_forever',1)
        await self.db.set_group_auto(-10,True)
        self.assertIsNotNone((await self.reserve('auto-empty',chat=-10,auto=True))[1])
        self.assertTrue((await self.db.get_group(-10)).auto_enabled)
        self.assertIsNone((await self.reserve('manual-funded',chat=-10))[1])

    async def test_restart_releases_only_proven_reserved_calls_and_keeps_sending_unknown(self):
        reserved,_=await self.reserve('not-sent')
        sending,_=await self.reserve('may-have-sent')
        await self.db.mark_financial_sending(sending,self.quote,True)
        await self.db.close();await self.db.open()
        await self.db.recover_paid_calls();await self.db.recover_financial_calls()
        self.assertEqual((await self.call_row(reserved))['state'],'not-sent')
        self.assertEqual((await self.call_row(sending))['state'],'unknown')
        self.assertEqual((await self.db.money_balance('user',1))['held_atoms'],to_atoms('100'))
        self.assertIsNone((await self.reserve('not-sent'))[1])
        self.assertIsNotNone((await self.reserve('may-have-sent'))[1])

    async def test_empty_personal_budget_does_not_block_funded_auto_group(self):
        self.db.money_settings=MoneySettings(user_monthly_bazariki='0',global_daily_rub='10')
        await self.db.ensure_group(-10,'Synthetic')
        req=await self.db.create_access_request('group',-10,'Synthetic',1,None,'synthetic',0)
        await self.db.decide_access_request(req.id,'approve_forever',1)
        await self.db.set_group_auto(-10,True)
        self.assertIsNotNone((await self.reserve('manual-empty',chat=-10))[1])
        self.assertIsNone((await self.reserve('auto-funded',chat=-10,auto=True))[1])

    async def test_retry_preserves_prior_evidence_reserve_and_limit(self):
        for state, remote, used in (("mismatch", "0.3", 1), ("overrun", "11", 12)):
            with self.subTest(state=state):
                job, reason = await self.reserve(state)
                self.assertIsNone(reason)
                await self.response(job, "0.2", GenerationCost("verified", Decimal(remote)))
                before = await self.call_row(job)
                self.assertEqual(before["state"], state)
                for new in (GenerationCost("unavailable"), GenerationCost("mismatch"),
                            GenerationCost("verified", Decimal("0.2"))):
                    client = SimpleNamespace(generation_cost=AsyncMock(return_value=new))
                    after = await self.db.reconcile_financial_call(job, client)
                    self.assertEqual(after, before)
                    stats = await self.db.daily_statistics()
                    self.assertEqual(stats.states[state], 1)
                    self.assertEqual(stats.used_atoms, to_atoms(used, rub=True))
                    self.assertEqual(stats.rows[0]["known_cost_rub"], 0)
                    self.assertEqual((await self.db.money_balance("user", 1))["held_atoms"],
                                     to_atoms(1 if state == "mismatch" else 2, rub=True))

    async def test_retry_preserves_identity_conflict_without_generation_amount(self):
        job, _ = await self.reserve()
        await self.response(job, "0.2", GenerationCost("mismatch"))
        await self.db.finalize_financial_response(job, GenerationCost("unavailable"))
        self.assertEqual((await self.call_row(job))["state"], "mismatch")
        self.assertEqual((await self.db.daily_statistics()).used_atoms, to_atoms(1, rub=True))

    async def test_unrepresentable_reported_overrun_blocks_all_models(self):
        job, _ = await self.reserve()
        await self.db.mark_financial_sending(job, self.quote, True)
        result = SimpleNamespace(text="synthetic", cost=Decimal("10000001"), duration_seconds=2)
        await self.db.record_financial_response(job, result)
        self.assertIsNone((await self.db.daily_statistics()).used_atoms)
        await self.db.interrupt_financial_call(job)
        await self.db.recover_financial_calls()
        await self.db.finalize_financial_response(job, GenerationCost("verified", Decimal("0.2")))
        row = await self.call_row(job)
        self.assertEqual((row["state"], row["provider_atoms"]), ("overrun", None))
        self.assertIsNotNone((await self.reserve("other", provider="other/model"))[1])
        self.assertEqual((await self.db.daily_statistics()).frozen, ["synthetic/asr"])

    async def test_recovery_upgrades_interrupted_overrun_from_previous_release(self):
        job, _ = await self.reserve()
        await self.db.mark_financial_sending(job, self.quote, True)
        await self.db.db.execute("UPDATE financial_calls SET state='unknown',usage_rub='8' WHERE job_id=?", (job,))
        await self.db.db.commit()
        await self.db.recover_financial_calls()
        await self.db.recover_financial_calls()
        stats = await self.db.daily_statistics()
        self.assertEqual((stats.states, stats.used_atoms), ({"overrun": 1}, to_atoms(8, rub=True)))
        self.assertIsNotNone((await self.reserve("other"))[1])

    async def test_conflict_cannot_be_erased_by_a_later_higher_matching_price(self):
        job, _ = await self.reserve()
        await self.response(job, "0.3", GenerationCost("verified", Decimal("0.2")))
        await self.db.finalize_financial_response(job, GenerationCost("verified", Decimal("0.3")))
        row = await self.call_row(job)
        self.assertEqual((row["state"], row["generation_rub"]), ("mismatch", "0.2"))
        await self.db.finalize_financial_response(job, GenerationCost("verified", Decimal("12")))
        row = await self.call_row(job)
        self.assertEqual((row["state"], row["generation_rub"]), ("overrun", "12"))
        self.assertEqual((await self.db.daily_statistics()).used_atoms, to_atoms(12, rub=True))

    async def interrupted_usage(self):
        job, reason = await self.reserve()
        self.assertIsNone(reason)
        await self.db.mark_financial_sending(job, self.quote, True)
        await self.db.record_financial_response(job, SimpleNamespace(
            text="synthetic", cost=Decimal("0.2"), duration_seconds=2, generation_id="gen_synthetic"))
        await self.db.interrupt_financial_call(job)
        self.assertEqual((await self.call_row(job))["state"], "unknown")
        return job

    async def check_late_overrun(self, job):
        row = await self.call_row(job)
        self.assertEqual((row["state"], row["generation_rub"]), ("overrun", "11"))
        stats = await self.db.daily_statistics()
        self.assertEqual(stats.used_atoms, to_atoms(11, rub=True))
        self.assertEqual(max(0, to_atoms(10, rub=True) - stats.used_atoms), 0)
        self.assertEqual(stats.frozen, ["synthetic/asr"])
        self.assertIn("приостановлена", (await self.reserve("next"))[1])
        self.assertIn("общий", (await self.reserve("other", provider="other/model"))[1])

    async def test_concurrent_reconciliation_shares_metadata_and_preserves_overrun(self):
        job = await self.interrupted_usage()
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return GenerationCost("verified", Decimal("11"))

        first = SimpleNamespace(generation_cost=AsyncMock(side_effect=delayed))
        second = SimpleNamespace(generation_cost=AsyncMock(return_value=GenerationCost("unavailable")))
        task = asyncio.create_task(self.db.reconcile_financial_call(job, first))
        await asyncio.wait_for(entered.wait(), 5)
        waiter = asyncio.create_task(self.db.reconcile_financial_call(job, second))
        try:
            await asyncio.sleep(0)  # let the second caller join while the GET is blocked
            before = await self.db.money_balance("user", 1)
        finally:
            release.set()
            results = await asyncio.gather(task, waiter)
        await self.check_late_overrun(job)
        self.assertEqual(results[0], results[1])
        first.generation_cost.assert_awaited_once()
        second.generation_cost.assert_not_awaited()
        self.assertEqual(before["held_atoms"], to_atoms(1, rub=True))
        after = await self.db.money_balance("user", 1)
        self.assertEqual((after["free_atoms"], after["held_atoms"]),
                         (before["free_atoms"], before["held_atoms"]))

    async def test_already_inflight_verification_after_settlement_never_recharges(self):
        job = await self.interrupted_usage()
        other = Database(self.db.path, self.db.money_settings)
        await other.open()
        self.addAsyncCleanup(other.close)
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return GenerationCost("verified", Decimal("11"))

        client = SimpleNamespace(generation_cost=AsyncMock(side_effect=delayed))
        task = asyncio.create_task(other.reconcile_financial_call(job, client))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            missing = SimpleNamespace(generation_cost=AsyncMock(return_value=GenerationCost("unavailable")))
            row = await self.db.reconcile_financial_call(job, missing)
            self.assertEqual((row["state"], row["final_rub"]), ("settled", "0.2"))
        finally:
            release.set()
            await task
        await self.check_late_overrun(job)
        balance = await self.db.money_balance("user", 1)
        self.assertEqual(balance["held_atoms"], 0)
        self.assertEqual(balance["free_atoms"], to_atoms(1000) - to_atoms("0.2", rub=True))
        row = await (await self.db.db.execute(
            "SELECT state,actual_rub FROM money_reservations WHERE reservation_id=?", (job,))).fetchone()
        self.assertEqual(tuple(row), ("settled", "0.2"))

    async def test_cancelled_reconciliation_waiter_cannot_cancel_other_callers(self):
        job = await self.interrupted_usage()
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return GenerationCost("verified", Decimal("0.2"))

        client = SimpleNamespace(generation_cost=AsyncMock(side_effect=delayed))
        owner = asyncio.create_task(self.db.reconcile_financial_call(job, client))
        await asyncio.wait_for(entered.wait(), 5)
        waiter = asyncio.create_task(self.db.reconcile_financial_call(job, client))
        try:
            await asyncio.sleep(0)
            owner.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await owner
        finally:
            release.set()
            row = await waiter
        self.assertEqual(row["state"], "settled")
        client.generation_cost.assert_awaited_once()
        self.assertEqual(self.db._reconciliations, {})
        self.assertEqual((await self.db.money_balance("user", 1))["free_atoms"],
                         to_atoms(1000) - to_atoms("0.2", rub=True))

    async def test_late_conflicting_price_inside_bound_does_not_change_charge(self):
        job, _ = await self.reserve()
        await self.response(job, "0.2")
        await self.db.finalize_financial_response(job, GenerationCost("verified", Decimal("0.3")))
        row = await self.call_row(job)
        self.assertEqual((row["state"], row["generation_rub"], row["final_rub"]), ("mismatch", "0.3", "0.2"))
        self.assertEqual((await self.db.daily_statistics()).used_atoms, to_atoms(1, rub=True))
        self.assertEqual((await self.db.money_balance("user", 1))["free_atoms"],
                         to_atoms(1000) - to_atoms("0.2", rub=True))
