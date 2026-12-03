import concurrent.futures
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import job_mate as core


class Workspace(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'workspace'
        self.resume = self.base / 'resume.txt'
        self.resume.write_text('Synthetic candidate: two years of frontend experience.', encoding='utf-8')
        self.target = dict(platform='boss', account='synthetic', company='Example Ltd', title='Frontend', threadKey='visible-1')
        self.profile = dict(candidateFacts='resume.txt: two years frontend', targetRoles=['Frontend'], locations=['Shanghai'], salary=None, requirements=[], exclusions=['outsourcing'], authorization=[], confirmation='Synthetic user confirmed')
        self.clock = patch.object(core, 'now', return_value=1800000000)
        self.time = self.clock.start()
        self.addCleanup(self.clock.stop)

    def call(self, op, **kw):
        if op == 'record' and kw.get('kind') == 'inbound':
            kw.setdefault('messageKey', 'visible-message-' + kw.get('text', ''))
        return core.execute(self.root, dict(op=op, **kw))

    def setup_profile(self):
        self.call('stage_resume', source=str(self.resume))
        return self.call('configure', revision=1, profile=self.profile)

    def begin(self, skill='apply', noSend=False, actions=None, **kwargs):
        if not self.root.exists():
            self.setup_profile()
        result = self.call('begin', revision=self.call('snapshot')['revision'], skill=skill, account='synthetic', accountEvidence='Visible synthetic account', noSend=noSend, actions=actions or ([] if noSend else ['greet']), authorizationEvidence='Synthetic user explicitly permits the selected actions', **kwargs)
        self.run = result['result']['id']
        return result

    def screen(self, target=None, result='qualified', facts=None):
        return self.call('record', runId=self.run, kind='screen', target=target or self.target, result=result,
                         reasons=['Visible responsibilities and transferable synthetic experience'],
                         facts={'source': 'list', 'activity': '今日活跃'} if facts is None else facts)

    def visit(self, kind='list', outcome='loaded', **kwargs):
        checkpoint = kwargs.pop('checkpoint', None)
        reservation = self.call('reserve_visit', runId=self.run, kind=kind, **kwargs)['result']
        observed = {'checkpoint': checkpoint} if checkpoint and outcome == 'loaded' else {}
        self.call('finish_page', runId=self.run, pageActionId=reservation['id'], status=outcome,
                  evidence='Synthetic page has settled', **observed)
        return reservation

    def prepare(self, kind='greet', target=None, **kw):
        return self.call('prepare', runId=self.run, target=target or self.target, kind=kind, text=kw.pop('text', 'Synthetic greeting'), **kw)['result']['id']

    def historical_message(self, kind, key, days_ago, **fields):
        return {'kind': kind, 'messageKey': key, 'at': core.stamp(self.time.return_value - days_ago * 86400),
                'text': 'Synthetic message ' + key, **fields}

    def import_history(self, *messages, target=None):
        return self.call('import_history', runId=self.run, target=target or self.target, messages=list(messages),
                         evidence='Synthetic page: confirmed conversation, message direction and timestamps')

    def assertProblem(self, code, op, **kwargs):
        with self.assertRaises(core.Problem) as cm:
            self.call(op, **kwargs)
        self.assertEqual(cm.exception.code, code)

    def test_snapshot_has_no_side_effect(self):
        self.assertFalse(self.call('snapshot')['configured'])
        self.assertFalse(self.root.exists())

    def test_first_use_stages_original_and_preserves_authorization(self):
        self.setup_profile()
        s = self.call('snapshot')
        self.assertTrue(s['configured'])
        self.assertEqual(Path(s['resume']['path']).read_bytes(), self.resume.read_bytes())
        self.assertEqual(s['profile']['authorization'], [])

    def test_minimal_profile_without_resume_or_authorization_prompt(self):
        self.call('configure', revision=0, profile=dict(targetRoles=['Frontend'], locations=['Shanghai']))
        self.run = self.call('begin', revision=1, skill='apply', account='synthetic', accountEvidence='page',
                             actions=['greet'])['result']['id']
        self.screen()
        self.assertIsInstance(self.prepare(), str)

    def test_stale_profile_does_not_overwrite(self):
        self.setup_profile()
        self.assertProblem('STALE_REVISION', 'configure', revision=1, profile=self.profile)
        self.assertEqual(self.call('snapshot')['revision'], 2)

    def test_no_send_overrides_permission(self):
        self.begin(noSend=True, actions=['greet']); self.screen()
        self.assertProblem('NO_SEND', 'prepare', runId=self.run, target=self.target, kind='greet', text='hello')
        self.assertEqual(self.call('snapshot')['attempts'], [])

    def test_read_only_followup_does_not_require_irrelevant_preferences(self):
        self.call('stage_resume', source=str(self.resume))
        self.begin(skill='followup', noSend=True)
        self.call('record', runId=self.run, target=self.target, kind='inbound', text='Synthetic HR question')
        self.assertEqual(len(self.call('snapshot')['records']), 1)
        self.assertFalse(self.call('snapshot')['configured'])

    def test_scope_and_account(self):
        self.begin(targets=['other'])
        self.assertProblem('OUT_OF_SCOPE', 'prepare', runId=self.run, target=self.target, kind='greet', text='hello')
        wrong = dict(self.target, account='other')
        self.assertProblem('ACCOUNT_MISMATCH', 'record', runId=self.run, target=wrong, kind='inbound', text='x')

    def test_existing_boss_workspace_and_inflight_run_keep_their_platform(self):
        self.begin()
        with sqlite3.connect(self.root / 'job-mate.sqlite3') as connection:
            data, = connection.execute('SELECT data FROM workspace').fetchone()
            saved = json.loads(data)
            del saved['platform'], saved['run']['platform']
            connection.execute('UPDATE workspace SET data=?', (json.dumps(saved),))

        self.assertEqual(self.call('snapshot')['platform'], 'boss')
        self.screen()
        self.assertIsInstance(self.prepare(), str)
        self.call('end', runId=self.run)
        self.assertProblem('PLATFORM_MISMATCH', 'begin', revision=self.call('snapshot')['revision'],
                           skill='followup', platform='zhaopin', account='synthetic', accountEvidence='page')

    def test_zhaopin_restriction_binds_the_workspace_before_login(self):
        hold = self.call('restrict_access', platform='zhaopin', notice='Synthetic verification prompt')
        snapshot = self.call('snapshot')
        self.assertEqual(snapshot['platform'], 'zhaopin')
        self.assertIsNone(snapshot['account'])
        self.assertEqual(snapshot['accessRestriction'], hold['result'])
        self.assertProblem('PLATFORM_MISMATCH', 'restrict_access', platform='boss', notice='Other platform')
        self.assertProblem('PLATFORM_RESTRICTED', 'begin', revision=hold['revision'], platform='zhaopin',
                           skill='followup', account='synthetic', accountEvidence='page')

    def test_zhaopin_can_greet_and_apply_with_platform_resume_then_reconcile(self):
        self.call('configure', revision=0, profile=self.profile)
        self.begin(actions=['greet', 'resume'], platform='zhaopin')
        target = dict(self.target, platform='zhaopin')
        self.assertIsNone(self.call('snapshot')['resume'])
        self.assertProblem('INVALID_TARGET', 'record', runId=self.run, kind='screen', target=self.target)
        self.visit('detail')
        self.screen(target=target, facts={'source': 'detail', 'activity': '在线'})
        self.time.return_value += 60

        greet = self.prepare(target=target, text='Use the platform greeting')
        self.call('guard', runId=self.run, attemptId=greet, target=target, text='Use the platform greeting')
        self.call('finish', runId=self.run, attemptId=greet, status='sent',
                  evidence='New greeting bubble', actualText='Synthetic default greeting')
        self.time.return_value += 60
        resume_label = 'Online résumé · Synthetic update date'
        application = self.prepare('resume', target=target, text=resume_label, resumeSource='platform')
        request = dict(runId=self.run, attemptId=application, target=target, text=resume_label)
        self.assertProblem('RESUME_MISMATCH', 'guard', **request)
        self.call('guard', **request, resumeSource='platform')
        self.call('finish', runId=self.run, attemptId=application, status='uncertain',
                  evidence='Application button disappeared')
        self.assertEqual(self.call('snapshot')['records'][0]['status'], 'uncertain')
        progress = self.call('end', runId=self.run)['result']['searchProgress']
        self.assertEqual((progress['sent'], progress['resumeSent']), (1, 0))
        self.assertEqual(progress['visits']['detail']['loaded'], 1)

        self.call('reconcile', attemptId=application, status='sent', evidence='Exact application in platform history')
        self.assertEqual(self.call('snapshot')['lastSearch']['resumeSent'], 1)
        self.begin(actions=['resume'], platform='zhaopin', targets=[target['threadKey']])
        self.time.return_value += 2
        self.assertProblem('INVALID_TARGET', 'reserve_visit', runId=self.run, kind='detail')
        self.visit('detail', target=target)
        self.screen(target=target)
        self.assertProblem('ALREADY_SENT', 'prepare', runId=self.run, kind='resume', target=target,
                           resumeSource='platform', text='Newer version of the online résumé')

    def test_zhaopin_account_attachment_obeys_followup_history_and_request(self):
        begin = dict(revision=0, skill='followup', platform='zhaopin', account='synthetic',
                     accountEvidence='page', actions=['resume'])
        self.assertProblem('NOT_AUTHORIZED', 'begin', **begin)
        self.run = self.call('begin', **begin, authorizationEvidence='Synthetic permission')['result']['id']
        target = dict(self.target, platform='zhaopin')
        self.call('record', runId=self.run, kind='inbound', target=target, text='Could you send a résumé?')
        resume = dict(runId=self.run, kind='resume', target=target, text='Example.pdf · Uploaded today',
                      resumeSource='platform')
        self.assertProblem('REPLY_REQUIRED', 'prepare', **resume)
        attempt = self.call('prepare', **resume, requestEvidence='Could you send a résumé?')['result']
        self.call('guard', runId=self.run, attemptId=attempt['id'], target=target,
                  text=resume['text'], resumeSource='platform')
        result = self.call('finish', runId=self.run, attemptId=attempt['id'], status='sent',
                           evidence='New attachment card in the conversation')['result']
        self.assertEqual((result['resumeSource'], result['status']), ('platform', 'sent'))

    def test_51job_can_review_application_progress_without_allowing_chat(self):
        begin = dict(revision=0, skill='followup', platform='51job', account='synthetic',
                     accountEvidence='Synthetic account header')
        self.assertProblem('OUT_OF_SCOPE', 'begin', **begin, actions=['reply'])
        self.assertProblem('INVALID_INPUT', 'begin', **begin, noSend=True, actions=['reply'])
        self.run = self.call('begin', **begin, noSend=True)['result']['id']
        self.visit('browse')
        target = dict(self.target, platform='51job')
        self.call('record', runId=self.run, target=target, kind='observe', observed='info',
                  note='Synthetic application viewed status')
        self.assertProblem('NO_SEND', 'prepare', runId=self.run, kind='reply', target=target, text='Hello')
        self.call('end', runId=self.run)

        snapshot = self.call('snapshot')
        self.assertFalse(snapshot['configured'])
        configured = self.call('configure', revision=snapshot['revision'], profile=self.profile)
        search = {**begin, 'skill': 'apply', 'revision': configured['revision']}
        self.assertProblem('INVALID_INPUT', 'begin', **search, actions=['greet'])
        readonly_search = self.call('begin', **search, noSend=True)
        self.assertEqual(readonly_search['result']['actions'], [])

    def test_51job_direct_application_is_counted_after_history_verification(self):
        configured = self.call('configure', revision=0, profile=self.profile)
        begin = dict(revision=configured['revision'], skill='apply', platform='51job', account='synthetic',
                     accountEvidence='Synthetic account header', actions=['resume'])
        self.assertProblem('NOT_AUTHORIZED', 'begin', **begin)
        self.begin(actions=['resume'], platform='51job')
        self.visit('detail')
        target = dict(self.target, platform='51job', threadKey='job:12345')
        self.screen(target, facts={'source': 'detail'})
        resume = dict(runId=self.run, target=target, kind='resume', text='Synthetic online résumé')
        self.assertProblem('INVALID_RESUME_SOURCE', 'prepare', **resume)
        attempt = self.call('prepare', **resume, resumeSource='platform')['result']['id']
        self.time.return_value += 60
        self.call('guard', runId=self.run, attemptId=attempt, target=target, text=resume['text'],
                  resumeSource='platform', entry=True)
        self.call('finish', runId=self.run, attemptId=attempt, status='uncertain',
                  evidence='Synthetic redirect to mobile chat QR')
        results = self.call('end', runId=self.run)['result']['searchProgress']
        self.assertEqual((results['sent'], results['resumeSent'], results['visits']['detail']['loaded']), (0, 0, 1))

        self.begin(skill='followup', noSend=True, platform='51job')
        self.time.return_value += 2
        self.visit('browse')
        self.call('end', runId=self.run)
        self.call('reconcile', attemptId=attempt, status='sent',
                  evidence='Synthetic new application row for job 12345 and matching résumé')
        self.assertEqual(self.call('snapshot')['lastSearch']['resumeSent'], 1)

        self.begin(actions=['resume'], platform='51job')
        self.screen(target)
        self.assertProblem('ALREADY_SENT', 'prepare', **{**resume, 'runId': self.run}, resumeSource='platform',
                           requestEvidence='Synthetic request to apply again')

    def test_liepin_counts_the_platform_greeting_after_history_settles(self):
        self.begin(platform='liepin', actions=['greet'])
        self.visit('detail')
        target = dict(self.target, platform='liepin', threadKey='job:12345')
        facts = {'source': 'detail', 'activity': '7分钟前在线'}
        self.screen(target, facts=facts)
        self.assertProblem('ACTIVITY_REQUIRED', 'prepare', runId=self.run, target=target,
                           kind='greet', text='使用平台预设')
        self.screen(target, facts={**facts, 'activityBasis': 'Synthetic activity label is within one day'})
        greeting = self.prepare(target=target, text='使用平台预设')
        self.time.return_value += 60
        self.call('guard', runId=self.run, attemptId=greeting, target=target, text='使用平台预设', entry=True)
        self.call('finish', runId=self.run, attemptId=greeting, status='sent',
                  evidence='Synthetic sender bubble appeared after the chat history loaded',
                  actualText='Synthetic automatic greeting')
        self.assertProblem('ALREADY_CONTACTED', 'prepare', runId=self.run, target=target,
                           kind='greet', text='Duplicate manual greeting')
        progress = self.call('end', runId=self.run)['result']['searchProgress']
        self.assertEqual((progress['sent'], progress['resumeSent']), (1, 0))
        history = self.call('snapshot')['records'][0]['history']
        self.assertEqual(history[-1]['text'], 'Synthetic automatic greeting')

    def test_liepin_rechecks_online_resume_and_attachment_before_final_submission(self):
        self.call('configure', revision=0, profile=self.profile)
        self.begin(platform='liepin', actions=['resume'])
        target = dict(self.target, platform='liepin', threadKey='job:12345')
        self.screen(target, facts={'source': 'detail'})
        resume = dict(runId=self.run, target=target, text='Default online résumé + Example.pdf')
        self.assertProblem('INVALID_RESUME_SOURCE', 'prepare', **resume, kind='resume')
        attempt = self.call('prepare', **resume, kind='resume', resumeSource='platform')['result']['id']
        request = dict(**resume, attemptId=attempt, resumeSource='platform')

        entry = self.call('guard', **request, entry=True)['result']['id']
        self.call('finish_page', runId=self.run, pageActionId=entry, status='no_send',
                  evidence='Synthetic attachment selection dialog is open')
        self.assertProblem('OUTBOUND_TOO_SOON', 'guard', **request)
        self.time.return_value += 60
        self.assertProblem('CONTENT_CHANGED', 'guard', **{**request, 'text': 'A different attachment'})
        self.call('guard', **request)
        self.call('finish', runId=self.run, attemptId=attempt, status='sent',
                  evidence='Synthetic application record for job 12345')
        progress = self.call('end', runId=self.run)['result']['searchProgress']
        self.assertEqual((progress['sent'], progress['resumeSent']), (0, 1))

    def test_qualified_screen_is_required(self):
        self.begin(); self.screen(result='pending')
        self.assertProblem('SCREEN_REQUIRED', 'prepare', runId=self.run, target=self.target, kind='greet', text='hello')

    def test_relevance_does_not_grant_contact_and_activity_needs_page_evidence(self):
        self.begin()
        self.screen(result='related')
        self.assertEqual(self.call('snapshot')['records'][0]['status'], 'related')
        self.assertProblem('SCREEN_REQUIRED', 'prepare', runId=self.run, target=self.target, kind='greet', text='hello')
        self.screen(facts={'source': 'list'})
        self.assertProblem('ACTIVITY_REQUIRED', 'prepare', runId=self.run, target=self.target, kind='greet', text='hello')
        # A non-default label can meet this user's explicit time window.
        self.screen(facts={'source': 'detail', 'activity': '10天前活跃', 'activityBasis': 'Synthetic user explicitly allows 12 days'})
        attempt = self.prepare()
        self.screen(result='pending')
        self.assertProblem('SCREEN_REQUIRED', 'guard', runId=self.run, attemptId=attempt,
                           target=self.target, text='Synthetic greeting')

    def test_other_job_at_same_company_can_receive_its_first_greeting(self):
        self.begin()
        self.screen()
        attempt = self.prepare()
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='Synthetic greeting delivered')
        self.time.return_value += 20
        self.assertProblem('ALREADY_CONTACTED', 'prepare', runId=self.run, target=self.target,
                           kind='greet', text='Duplicate greeting')
        other_job = dict(self.target, threadKey='visible-2', title='Full stack')
        self.screen(other_job)
        self.assertIsInstance(self.prepare(target=other_job), str)

    def test_apply_resume_requires_current_authorization_even_with_saved_resume_permission(self):
        self.profile['authorization'] = ['greet', 'resume']
        configured = self.setup_profile()
        request = dict(revision=configured['revision'], skill='apply', account='synthetic',
                       accountEvidence='Synthetic account', actions=['resume'])
        self.assertProblem('NOT_AUTHORIZED', 'begin', **request, noSend=False)
        run = self.call('begin', **request, noSend=True)['result']
        digest = self.call('snapshot')['resume']['sha256']
        self.assertProblem('NO_SEND', 'prepare', runId=run['id'], target=self.target,
                           kind='resume', text=digest)

    def test_apply_can_send_confirmed_resume_to_qualified_job_without_inbound_request(self):
        self.begin(actions=['resume'], targets=[self.target['threadKey']])
        digest = self.call('snapshot')['resume']['sha256']
        request = dict(runId=self.run, target=self.target, kind='resume', text=digest)
        self.screen(result='pending')
        self.assertProblem('SCREEN_REQUIRED', 'prepare', **request)
        self.screen()
        self.assertProblem('NOT_AUTHORIZED', 'prepare', runId=self.run, target=self.target,
                           kind='greet', text='Synthetic greeting')
        self.assertProblem('RESUME_MISMATCH', 'prepare', **{**request, 'text': 'different resume hash'})
        attempt = self.prepare('resume', text=digest)
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text=digest)
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='Synthetic attachment delivered')
        self.time.return_value += 20
        self.assertProblem('ALREADY_SENT', 'prepare', **request)

    def test_followup_initial_inbound_requires_resume_request(self):
        self.begin(skill='followup', actions=['resume'])
        self.call('record', runId=self.run, target=self.target, kind='inbound', text='Synthetic HR message')
        digest = self.call('snapshot')['resume']['sha256']
        self.assertProblem('REPLY_REQUIRED', 'prepare', runId=self.run, target=self.target,
                           kind='resume', text=digest)
        self.assertIsInstance(self.prepare('resume', text=digest, requestEvidence='HR requested a resume'), str)

    def test_followup_can_proactively_send_resume_after_hr_reply(self):
        self.begin(skill='followup', actions=['resume'])
        # Import in reverse order to verify that message time controls eligibility.
        self.import_history(self.historical_message('inbound', 'hr-reply', 1),
                            self.historical_message('greet', 'my-greeting', 2))
        digest = self.call('snapshot')['resume']['sha256']
        attempt = self.prepare('resume', text=digest)
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text=digest)
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='Attachment delivered')
        self.assertProblem('ALREADY_SENT', 'prepare', runId=self.run, target=self.target,
                           kind='resume', text=digest)

    def test_followup_outgoing_after_initial_inbound_is_not_hr_reply(self):
        self.begin(skill='followup', actions=['resume'])
        self.import_history(self.historical_message('inbound', 'hr-hello', 2),
                            self.historical_message('reply', 'my-reply', 1))
        self.assertProblem('REPLY_REQUIRED', 'prepare', runId=self.run, target=self.target,
                           kind='resume', text=self.call('snapshot')['resume']['sha256'])

    def test_followup_read_receipt_is_not_hr_reply(self):
        self.begin(skill='followup', actions=['resume'])
        self.import_history(self.historical_message('greet', 'my-greeting', 2))
        self.call('record', runId=self.run, target=self.target, kind='observe', observed='info', note='Read')
        self.assertProblem('REPLY_REQUIRED', 'prepare', runId=self.run, target=self.target,
                           kind='resume', text=self.call('snapshot')['resume']['sha256'])

    def test_resume_request_allows_resend_in_either_phase(self):
        for phase in ('apply', 'followup'):
            with self.subTest(phase=phase):
                self.root = self.base / phase
                self.begin(skill=phase, actions=['resume'])
                digest = self.call('snapshot')['resume']['sha256']
                if phase == 'apply':
                    self.screen()
                else:
                    self.import_history(self.historical_message('resume', 'previous-resume', 2, text=digest),
                                        self.historical_message('inbound', 'request-again', 1))
                for _ in range(2):
                    attempt = self.prepare('resume', text=digest, requestEvidence='HR asks for the resume')
                    self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text=digest)
                    self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='Attachment delivered')
                    self.time.return_value += 60
                self.assertEqual(self.call('snapshot')['attempts'][-1]['requestEvidence'], 'HR asks for the resume')

    def test_request_does_not_bypass_uncertain_send_or_hash_check(self):
        self.begin(skill='followup', actions=['resume'])
        self.call('record', runId=self.run, target=self.target, kind='inbound', text='Please send resume')
        request = dict(runId=self.run, target=self.target, kind='resume', requestEvidence='HR asks')
        self.assertProblem('RESUME_MISMATCH', 'prepare', **request, text='wrong hash')
        digest = self.call('snapshot')['resume']['sha256']
        attempt = self.prepare('resume', text=digest, requestEvidence='HR asks')
        self.call('finish', runId=self.run, attemptId=attempt, status='uncertain', evidence='Page timed out')
        self.assertProblem('UNRESOLVED_SEND', 'prepare', **request, text=digest)

    def test_followup_resume_still_requires_user_permission(self):
        self.setup_profile()
        self.assertProblem('NOT_AUTHORIZED', 'begin', revision=self.call('snapshot')['revision'],
                           skill='followup', account='synthetic', accountEvidence='Page',
                           actions=['resume'], noSend=False)

    def test_followup_can_review_and_send_resume_without_search_preferences(self):
        staged = self.call('stage_resume', source=str(self.resume), extractedText='Full resume text')
        self.call('configure', revision=staged['revision'], profile=dict(
            candidateFacts='resume.txt: two years frontend', authorization=['resume']))
        snap = self.call('snapshot')
        self.assertFalse(snap['configured'])
        self.assertProblem('ONBOARDING_REQUIRED', 'begin', revision=snap['revision'], skill='apply',
                           account='synthetic', accountEvidence='Page', noSend=True)
        run = self.call('begin', revision=snap['revision'], skill='followup', account='synthetic',
                        accountEvidence='Page', actions=['resume'], noSend=False)['result']
        self.call('record', runId=run['id'], target=self.target, kind='inbound', text='Please send resume')
        digest = snap['resume']['sha256']
        attempt = self.call('prepare', runId=run['id'], target=self.target, kind='resume',
                            text=digest, requestEvidence='HR asked for resume')['result']['id']
        self.call('guard', runId=run['id'], attemptId=attempt, target=self.target, text=digest)
        self.call('finish', runId=run['id'], attemptId=attempt, status='sent', evidence='Attachment sent')

    def test_interview_observed_decision_updates_without_duplicating(self):
        self.begin(skill='followup', actions=['reply'])
        self.call('record', runId=self.run, kind='observe', target=self.target,
                  observed='interview_invited', note='Interview on Wed 15:00 or Thu 10:00?')
        updated = self.call('decide', runId=self.run, target=self.target,
                            key='interview:' + self.target['threadKey'],
                            question='Pick Wed 15:00 or Thu 10:00?')['result']
        decisions = self.call('snapshot')['decisions']
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]['id'], updated['id'])
        self.assertEqual(decisions[0]['question'], 'Pick Wed 15:00 or Thu 10:00?')

    def test_compact_snapshot_page_timing_and_failed_count(self):
        self.call('stage_resume', source=str(self.resume), extractedText='Sensitive full text')
        self.call('configure', revision=1, profile=self.profile)
        self.begin()
        self.visit()
        self.screen()
        attempt = self.prepare()
        self.call('finish', runId=self.run, attemptId=attempt, status='failed_no_send', evidence='not sent')
        excluded = dict(self.target, threadKey='closed-1')
        self.screen(excluded, result='excluded')
        self.call('end', runId=self.run)
        full = self.call('snapshot')
        self.assertEqual(full['counts']['failed_no_send'], 1)
        self.assertEqual(full['pagePace']['nextVisitAt'], '2027-01-15T08:00:01.500Z')
        compact = self.call('snapshot', compact=True)
        self.assertTrue(compact['compact'])
        self.assertNotIn('events', compact)
        self.assertEqual(compact['attempts'], [])
        self.assertNotIn('extractedText', compact['resume'])
        self.assertTrue(compact['resume']['hasExtractedText'])
        by_key = {r['threadKey']: r for r in compact['records']}
        self.assertNotIn('history', by_key['closed-1'])
        self.assertEqual(by_key['closed-1']['historyCount'], 1)
        self.assertIn('history', by_key[self.target['threadKey']])

    def test_apply_records_greeting_and_resume_as_separate_sends_to_the_same_job(self):
        self.begin(actions=['greet', 'resume'], maxActions=2)
        self.screen()
        greeting = self.prepare()
        self.call('guard', runId=self.run, attemptId=greeting, target=self.target, text='Synthetic greeting')
        self.call('finish', runId=self.run, attemptId=greeting, status='sent',
                  evidence='Synthetic greeting delivered', actualText='Platform greeting')
        self.time.return_value += 60
        digest = self.call('snapshot')['resume']['sha256']
        application = self.prepare('resume', text=digest)
        self.call('guard', runId=self.run, attemptId=application, target=self.target, text=digest)
        self.call('finish', runId=self.run, attemptId=application, status='sent',
                  evidence='Synthetic resume attachment delivered')
        self.call('end', runId=self.run)
        sent = [event for event in self.call('snapshot')['records'][0]['history'] if event.get('status') == 'sent']
        self.assertEqual([(event['kind'], event['text']) for event in sent],
                         [('greet', 'Platform greeting'), ('resume', digest)])

    def test_send_lifecycle_and_no_double_finish(self):
        self.begin(); self.screen(); attempt = self.prepare()
        self.assertProblem('GUARD_REQUIRED', 'finish', runId=self.run, attemptId=attempt, status='sent', evidence='visible message')
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='visible sent bubble')
        self.assertProblem('ATTEMPT_CLOSED', 'finish', runId=self.run, attemptId=attempt, status='sent', evidence='again')
        self.call('end', runId=self.run)
        self.assertEqual(self.call('snapshot')['counts']['waiting'], 1)

    def test_guard_rechecks_content_target_and_pause(self):
        self.begin(); self.screen(); attempt = self.prepare()
        self.assertProblem('CONTENT_CHANGED', 'guard', runId=self.run, attemptId=attempt, target=self.target, text='changed')
        self.call('pause', paused=True)
        self.assertProblem('PAUSED', 'guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.call('finish', runId=self.run, attemptId=attempt, status='failed_no_send', evidence='not clicked')

    def test_unknown_end_blocks_new_send_until_reconciled(self):
        self.begin(); self.screen(); attempt = self.prepare()
        self.call('end', runId=self.run)
        self.assertEqual(self.call('snapshot')['counts']['uncertain'], 1)
        self.begin(); self.screen()
        self.assertProblem('UNRESOLVED_SEND', 'prepare', runId=self.run, target=self.target, kind='greet', text='retry')
        self.call('end', runId=self.run)
        self.call('reconcile', attemptId=attempt, status='sent', evidence='visible original sent message')
        self.begin(); self.screen(); self.time.return_value += 61
        self.assertProblem('ALREADY_CONTACTED', 'prepare', runId=self.run, target=self.target, kind='greet', text='retry')

    def test_explicit_recovery_preserves_attempt(self):
        self.begin(); self.screen(); attempt = self.prepare()
        self.assertProblem('RUN_ACTIVE', 'begin', revision=self.call('snapshot')['revision'], skill='apply', account='synthetic', accountEvidence='x', noSend=True)
        self.call('recover_run', runId=self.run, evidence='Synthetic executor has stopped')
        self.assertEqual(self.call('snapshot')['attempts'][0]['id'], attempt)
        self.assertEqual(self.call('snapshot')['attempts'][0]['status'], 'uncertain')

    def test_profile_and_resume_cannot_change_during_run(self):
        self.begin()
        self.assertProblem('RUN_ACTIVE', 'configure', revision=self.call('snapshot')['revision'], profile=self.profile)
        self.assertProblem('RUN_ACTIVE', 'stage_resume', source=str(self.resume))

    def test_new_resume_needs_fact_review(self):
        self.setup_profile()
        self.call('stage_resume', source=str(self.resume))
        self.assertProblem('ONBOARDING_REQUIRED', 'begin', revision=self.call('snapshot')['revision'], skill='apply', account='synthetic', accountEvidence='x', noSend=False)

    def test_only_successful_new_greetings_count_toward_twenty(self):
        self.begin(); self.screen(); attempt = self.prepare()
        self.call('finish', runId=self.run, attemptId=attempt, status='failed_no_send', evidence='not clicked')
        for i in range(20):
            target = dict(self.target, threadKey=str(i))
            self.screen(target)
            attempt = self.prepare(target=target, text='Hello')
            self.call('guard', runId=self.run, attemptId=attempt, target=target, text='Hello')
            self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='visible bubble')
            self.time.return_value += 60
        self.assertProblem('RUN_LIMIT', 'prepare', runId=self.run, target=self.target, kind='greet', text='again')

    def test_explicit_lower_bound_on_send_volume_is_not_required_for_read_only(self):
        self.begin(noSend=True)
        self.call('end', runId=self.run)
        self.assertEqual(self.call('snapshot')['attempts'], [])

    def test_spaced_page_loads_can_exceed_all_former_search_caps_in_one_stage(self):
        self.begin(noSend=True)
        for i in range(12):
            self.visit()
            self.time.return_value += 1.5
            self.visit('detail', target=dict(self.target, threadKey=f'job-{i}'))
            self.time.return_value += 1.5
        self.assertEqual(self.call('snapshot')['searchProgress']['visits'], {
            'list': {'attempted': 12, 'loaded': 12}, 'detail': {'attempted': 12, 'loaded': 12},
        })

    def test_burst_of_fifty_mixed_actions_within_one_second_has_no_permits(self):
        self.time.return_value = 0
        self.begin(noSend=True)
        self.visit()
        start = self.time.return_value
        for i in range(50):
            self.time.return_value = start + i / 50
            kind = ('list', 'detail', 'browse')[i % 3]
            self.assertProblem('VISIT_TOO_SOON', 'reserve_visit', runId=self.run, kind=kind, target=self.target)
        self.assertEqual(len(self.call('snapshot')['searchVisits']), 1)
        self.time.return_value = start + 1.499
        self.assertProblem('VISIT_TOO_SOON', 'reserve_visit', runId=self.run, kind='detail', target=self.target)
        self.time.return_value = start + 1.5
        self.visit('detail', target=self.target)

    def test_reopening_stage_and_restarting_process_preserve_fractional_pace(self):
        self.begin(noSend=True)
        self.visit()
        self.call('end', runId=self.run)
        self.begin(skill='followup', noSend=True)
        self.assertProblem('OUT_OF_SCOPE', 'reserve_visit', runId=self.run, kind='list')
        request = json.dumps(dict(op='reserve_visit', runId=self.run, kind='browse'))
        program = """import sys
from scripts import job_mate

clock = float(sys.argv.pop())
job_mate.now = lambda: clock
sys.exit(job_mate.main())
"""
        cmd = [sys.executable, '-c', program, '--workspace', str(self.root)]

        def reserve(elapsed):
            result = subprocess.run(cmd + [str(self.time.return_value + elapsed)], cwd=ROOT,
                                    input=request, text=True, capture_output=True)
            return json.loads(result.stdout)

        self.assertEqual(reserve(1.499)['error']['code'], 'VISIT_TOO_SOON')
        self.assertTrue(reserve(1.5)['ok'])
        self.assertEqual(reserve(4)['error']['code'], 'PAGE_IN_PROGRESS')

    def test_page_must_settle_before_next_transition_even_after_a_long_load(self):
        self.begin()
        pending = self.call('reserve_visit', runId=self.run, kind='list')['result']
        self.time.return_value += 120
        self.assertProblem('PAGE_IN_PROGRESS', 'reserve_visit', runId=self.run, kind='detail', target=self.target)
        self.screen()
        attempt = self.prepare()
        outward = dict(runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.assertProblem('PAGE_IN_PROGRESS', 'guard', **outward)
        self.assertProblem('PAGE_ACTION_MISMATCH', 'finish_page', runId=self.run, pageActionId='wrong',
                           status='loaded', evidence='Synthetic page loaded')
        self.call('finish_page', runId=self.run, pageActionId=pending['id'], status='loaded',
                  evidence='Synthetic listings rendered')
        self.assertProblem('VISIT_TOO_SOON', 'reserve_visit', runId=self.run, kind='browse')
        self.time.return_value += 59
        self.assertProblem('OUTBOUND_TOO_SOON', 'guard', **outward)
        self.time.return_value += 1
        self.call('guard', **outward)
        self.time.return_value += 60
        self.assertProblem('PAGE_IN_PROGRESS', 'reserve_visit', runId=self.run, kind='list')
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='Visible bubble')
        self.call('end', runId=self.run)
        self.begin(skill='followup', actions=['reply'])
        self.call('record', runId=self.run, target=self.target, kind='inbound', text='New question')
        reply = self.prepare(kind='reply', text='Answer')
        reply_guard = dict(runId=self.run, attemptId=reply, target=self.target, text='Answer')
        self.assertProblem('OUTBOUND_TOO_SOON', 'guard', **reply_guard)
        self.assertProblem('VISIT_TOO_SOON', 'reserve_visit', runId=self.run, kind='browse')
        self.time.return_value += 1.5
        self.visit('browse')
        self.assertProblem('OUTBOUND_TOO_SOON', 'guard', **reply_guard)
        self.time.return_value += 59
        self.assertProblem('OUTBOUND_TOO_SOON', 'guard', **reply_guard)
        self.time.return_value += 1
        self.call('guard', **reply_guard)

    def test_report_and_checkpoint_distinguish_charged_attempts_actual_results_and_pending(self):
        self.begin(noSend=True)
        self.visit(checkpoint={'location': 'Shanghai', 'query': 'UI engineer', 'position': 'page 2'})
        self.screen(result='pending')
        self.screen(dict(self.target, title='Same listing under another search term'), result='pending')
        self.screen(dict(self.target, threadKey='other'))
        self.time.return_value += 60
        self.visit(outcome='failed', checkpoint={'location': 'Shanghai', 'query': 'UI engineer', 'position': 'page 3'})
        report = self.call('end', runId=self.run, stopReason='pace')['result']['searchProgress']
        self.assertEqual(report['visits']['list'], {'attempted': 2, 'loaded': 1})
        self.assertEqual((report['candidates'], report['qualified'], report['sent']), (2, 1, 0))
        self.assertEqual(report['pending'][0]['threadKey'], self.target['threadKey'])
        self.assertEqual(report['stopReason'], 'pace')
        self.begin(noSend=True)
        saved = self.call('snapshot', compact=True)['lastSearch']
        self.assertEqual(saved['checkpoint']['position'], 'page 2')
        self.assertEqual(saved, report)

    def test_reconciliation_updates_report_with_actual_delivery(self):
        self.begin()
        self.screen()
        attempt = self.prepare()
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.call('finish', runId=self.run, attemptId=attempt, status='uncertain', evidence='Browser disconnected')
        ended = self.call('end', runId=self.run, stopReason='interrupted')['result']
        self.assertEqual(ended['searchProgress']['sent'], 0)
        self.call('reconcile', attemptId=attempt, status='sent', evidence='Original bubble visible after reconnect')
        self.assertEqual(self.call('snapshot')['lastSearch']['sent'], 1)

    def test_details_require_scoped_jobs_and_allow_a_needed_revisit_after_failure(self):
        targets = [dict(self.target, threadKey=str(i)) for i in range(2)]
        self.begin(noSend=True, targets=[t['threadKey'] for t in targets])
        self.assertProblem('OUT_OF_SCOPE', 'reserve_visit', runId=self.run, kind='detail', target=self.target)
        self.assertProblem('ACCOUNT_MISMATCH', 'reserve_visit', runId=self.run, kind='detail',
                           target=dict(targets[0], account='other'))
        self.visit('detail', target=targets[0], outcome='failed')
        self.call('end', runId=self.run)
        self.begin(noSend=True)
        self.time.return_value += 1.5
        self.visit('detail', target=dict(targets[0], title='Same listing under another keyword'))
        saved = self.call('snapshot')
        self.assertEqual([v['threadKey'] for v in saved['searchVisits']], ['0', '0'])
        self.assertEqual([v['status'] for v in saved['searchVisits']], ['failed', 'loaded'])
        self.assertEqual(saved['attempts'], [])

    def test_parallel_visit_reservations_allow_only_one_page_load(self):
        self.begin(noSend=True)
        cmd = [sys.executable, str(ROOT / 'scripts/job_mate.py'), '--workspace', str(self.root)]

        def reserve(kind):
            request = json.dumps(dict(op='reserve_visit', runId=self.run, kind=kind, target=self.target))
            return json.loads(subprocess.run(cmd, input=request, text=True, capture_output=True).stdout)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            reservations = [pool.submit(reserve, kind) for kind in ('list', 'detail')]
            results = [future.result() for future in reservations]
        self.assertEqual(sum(r['ok'] for r in results), 1)
        self.assertEqual([r['error']['code'] for r in results if not r['ok']], ['PAGE_IN_PROGRESS'])
        self.assertEqual(len(self.call('snapshot')['searchVisits']), 1)

    def test_platform_hold_blocks_browsing_and_sending_but_preserves_progress(self):
        self.begin()
        self.visit('detail', target=self.target)
        self.time.return_value += 60
        self.screen()
        attempt = self.prepare()
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        # The synthetic platform interrupts the page after the greeting entry was clicked.
        self.assertEqual(core.stamp(self.time.return_value), '2027-01-15T08:01:00Z')
        deadline = '2027-01-15T16:02:00+08:00'
        self.call('restrict_access', notice='Synthetic access restriction', resumeAt=deadline)
        self.call('pause', paused=False)
        self.assertProblem('PLATFORM_RESTRICTED', 'guard', runId=self.run, attemptId=attempt,
                           target=self.target, text='Synthetic greeting')
        self.assertProblem('PLATFORM_RESTRICTED', 'reserve_visit', runId=self.run, kind='list')
        self.assertProblem('PLATFORM_RESTRICTED', 'check_access')
        self.call('end', runId=self.run)
        saved = self.call('snapshot')
        self.assertEqual(saved['attempts'][0]['status'], 'uncertain')
        self.assertEqual(saved['records'][0]['history'][0]['result'], 'qualified')
        for skill in ('apply', 'followup'):
            self.assertProblem('PLATFORM_RESTRICTED', 'begin', revision=saved['revision'], skill=skill,
                               account='synthetic', accountEvidence='Synthetic account', noSend=True)
        self.assertProblem('PLATFORM_RESTRICTED', 'resume_access', revision=saved['revision'],
                           recoveryEvidence='Premature retry')
        self.time.return_value += 60
        self.assertProblem('PLATFORM_RESTRICTED', 'begin', revision=saved['revision'], skill='apply',
                           account='synthetic', accountEvidence='Synthetic account', noSend=True)
        self.assertProblem('INVALID_INPUT', 'resume_access', revision=saved['revision'])
        self.call('resume_access', revision=saved['revision'], recoveryEvidence='Synthetic user asks to continue after the deadline')
        self.begin()
        self.visit()
        self.assertProblem('UNRESOLVED_SEND', 'prepare', runId=self.run, target=self.target,
                           kind='greet', text='Do not resend')

    def test_user_page_deadline_and_recovery_keep_shared_pacing(self):
        self.begin(noSend=True, pageUntil=core.stamp(self.time.return_value + 90))
        self.call('reserve_visit', runId=self.run, kind='list')
        self.assertProblem('PAGE_IN_PROGRESS', 'end', runId=self.run)
        self.call('recover_run', runId=self.run, evidence='Synthetic browser executor stopped')
        last = self.call('snapshot')['lastSearch']
        self.assertEqual(last['visits']['list'], {'attempted': 1, 'loaded': 0})
        self.assertEqual(last['stopReason'], 'interrupted')
        self.begin(noSend=True, pageUntil=core.stamp(self.time.return_value + 90))
        self.assertProblem('VISIT_TOO_SOON', 'reserve_visit', runId=self.run, kind='list')
        self.time.return_value += 90
        self.assertProblem('PAGE_WINDOW_ENDED', 'reserve_visit', runId=self.run, kind='list')
        self.assertProblem('PAGE_WINDOW_ENDED', 'check_access')
        self.assertEqual(self.call('end', runId=self.run)['result']['searchProgress']['stopReason'], 'user_limit')

    def test_legacy_visits_keep_pace_and_pending_record_on_reopen(self):
        self.begin(noSend=True)
        self.screen(result='pending')
        self.call('end', runId=self.run)
        with sqlite3.connect(str(self.root / 'job-mate.sqlite3')) as db:
            raw, = db.execute('SELECT data FROM workspace').fetchone()
            saved = json.loads(raw)
            for key in ('pageAction', 'lastSearch', 'searchCheckpoint'):
                saved.pop(key, None)
            saved['searchVisits'] = [
                {'runId': self.run, 'ts': self.time.return_value - 60, 'kind': 'list'},
                {'runId': self.run, 'ts': self.time.return_value, 'kind': 'list'},
            ]
            db.execute('UPDATE workspace SET data=?', (json.dumps(saved),))
        self.begin(noSend=True)
        self.assertEqual(self.call('snapshot')['records'][0]['status'], 'pending')
        self.assertProblem('VISIT_TOO_SOON', 'reserve_visit', runId=self.run, kind='detail', target=self.target)
        self.time.return_value += 1.5
        self.visit()
        self.assertEqual(len(self.call('snapshot')['searchVisits']), 3)

    def test_restriction_before_first_run_or_without_reliable_recovery_time(self):
        for raw in (None, '2027-01-16T08:00:00', 'unreadable'):
            hold = self.call('restrict_access', notice='Synthetic verification required', resumeAt=raw)
            self.assertTrue(hold['result']['needsConfirmation'])
            self.assertIsNone(hold['result']['resumeAt'])
        self.call('pause', paused=True)
        saved = self.call('snapshot')
        self.assertEqual(saved['accessRestriction']['notice'], 'Synthetic verification required')
        self.assertProblem('PLATFORM_RESTRICTED', 'check_access')
        self.assertProblem('INVALID_INPUT', 'resume_access', revision=saved['revision'])
        self.call('resume_access', revision=saved['revision'], recoveryEvidence='Synthetic user confirmed access restored')
        self.assertTrue(self.call('snapshot')['paused'])
        self.assertIsNone(self.call('snapshot')['accessRestriction'])

    def test_later_notice_cannot_shorten_a_hold_or_skip_required_verification(self):
        self.call('restrict_access', notice='Synthetic verification with deadline',
                  resumeAt=core.stamp(self.time.return_value + 300), verificationRequired=True)
        updated = self.call('restrict_access', notice='Synthetic repeated notice',
                            resumeAt=core.stamp(self.time.return_value + 30))
        self.assertTrue(updated['result']['needsConfirmation'])
        self.time.return_value += 30
        self.assertProblem('PLATFORM_RESTRICTED', 'resume_access', revision=updated['revision'],
                           recoveryEvidence='Synthetic user confirmed')
        self.time.return_value += 270
        self.assertProblem('INVALID_INPUT', 'resume_access', revision=updated['revision'])
        self.call('resume_access', revision=updated['revision'], recoveryEvidence='Synthetic user completed verification')

    def test_user_specified_send_cap_is_respected(self):
        self.begin(maxActions=1); self.screen(); attempt = self.prepare(text='Hello')
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text='Hello')
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='bubble')
        other = dict(self.target, threadKey='other')
        self.screen(other)
        self.assertProblem('RUN_LIMIT', 'prepare', runId=self.run, target=other, kind='greet', text='Hello')

    def test_followup_can_cover_more_than_twenty_without_profile(self):
        self.run = self.call('begin', revision=0, skill='followup', noSend=False, actions=['reply'],
                             account='synthetic', accountEvidence='page')['result']['id']
        for i in range(21):
            target = dict(self.target, threadKey=str(i))
            self.call('record', runId=self.run, target=target, kind='inbound', text='Hello')
            attempt = self.prepare('reply', target=target, text='Reply')
            self.call('guard', runId=self.run, attemptId=attempt, target=target, text='Reply')
            self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='visible bubble')
            self.time.return_value += 60

    def test_commitment_requires_exact_approved_text(self):
        self.begin(skill='followup', actions=['reply'])
        self.call('record', runId=self.run, kind='inbound', target=self.target, text='Interview Wednesday?')
        d = self.call('decide', runId=self.run, target=self.target, question='Accept Wednesday?')['result']
        self.assertProblem('DECISION_REQUIRED', 'prepare', runId=self.run, target=self.target, kind='reply', text='yes', commitment=True)
        self.call('answer', revision=self.call('snapshot')['revision'], decisionId=d['id'], answer='yes', approvedText='Wednesday 3 pm works.')
        self.assertProblem('DECISION_REQUIRED', 'prepare', runId=self.run, target=self.target, kind='reply', text='Wednesday works.', commitment=True, decisionId=d['id'])
        attempt = self.prepare('reply', text='Wednesday 3 pm works.', commitment=True, decisionId=d['id'])
        self.assertIsInstance(attempt, str)

    def test_auto_greeting_records_actual_text(self):
        self.begin(); self.screen(); attempt = self.prepare()
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='visible auto greeting', actualText='Platform default greeting')
        e = self.call('snapshot')['records'][0]['history'][-1]
        self.assertEqual(e['text'], 'Platform default greeting')
        self.assertEqual(e['plannedText'], 'Synthetic greeting')

    def test_empty_conversation_continues_same_attempt_with_fresh_guard(self):
        self.begin(maxActions=1); self.screen(); attempt = self.prepare()
        # Substitute for an entry click that creates a conversation without sending.
        args = dict(runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        entry = self.call('guard', **args, entry=True)['result']
        self.time.return_value += 60
        self.assertProblem('PAGE_IN_PROGRESS', 'guard', **args)
        self.call('finish_page', runId=self.run, pageActionId=entry['id'], status='no_send',
                  evidence='Synthetic page: stable history and empty composer, no sent message')
        self.assertProblem('OUTBOUND_TOO_SOON', 'guard', **args)
        self.call('pause', paused=True)
        self.assertProblem('PAUSED', 'guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.call('pause', paused=False)
        self.time.return_value += 60
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='Synthetic manual message delivered')
        self.call('end', runId=self.run)
        s = self.call('snapshot')
        self.assertEqual(len(s['attempts']), 1)
        self.assertEqual(s['attempts'][0]['status'], 'sent')
        self.assertEqual(s['counts']['waiting'], 1)
        self.assertEqual(s['counts']['uncertain'], 0)

    def test_finished_entry_attempt_cannot_be_reused_for_manual_greeting(self):
        self.begin(); self.screen(); attempt = self.prepare()
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.call('finish', runId=self.run, attemptId=attempt, status='uncertain', evidence='Synthetic entry timed out')
        self.assertProblem('ATTEMPT_CLOSED', 'guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic greeting')
        self.assertProblem('UNRESOLVED_SEND', 'prepare', runId=self.run, target=self.target, kind='greet', text='retry')

    def test_greeting_length_default_boundary_and_explicit_override(self):
        self.begin(); self.screen()
        message = '你好，' + 'A' * 97
        self.assertProblem('GREETING_TOO_LONG', 'prepare', runId=self.run, target=self.target, kind='greet', text=message + '！', maxChars=100)
        self.assertEqual(self.call('snapshot')['attempts'], [])
        for invalid in (0, -1, True, 1.5, 10001):
            self.assertProblem('INVALID_INPUT', 'prepare', runId=self.run, target=self.target, kind='greet', text=message, maxChars=invalid)
        attempt = self.prepare(text=message + '！')
        self.assertNotIn('maxChars', self.call('snapshot')['attempts'][0])
        self.call('finish', runId=self.run, attemptId=attempt, status='failed_no_send', evidence='Synthetic cancellation before click')
        self.time.return_value += 61
        attempt = self.prepare(text=message + '！', maxChars=101)
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text=message + '！')
        # Actual platform text is evidence, not a draft to truncate or reject.
        actual = '平台自动招呼' * 30
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='Synthetic auto message delivered', actualText=actual)
        self.assertEqual(self.call('snapshot')['attempts'][-1]['actualText'], actual)
        self.assertProblem('ATTEMPT_CLOSED', 'guard', runId=self.run, attemptId=attempt, target=self.target, text=message + '！')

    def test_reconcile_preserves_actual_text_and_consumes_decision(self):
        self.begin(skill='followup', actions=['reply'])
        self.call('record', runId=self.run, kind='inbound', target=self.target, text='Interview?')
        d = self.call('decide', runId=self.run, target=self.target, question='Interview?')['result']
        self.call('answer', revision=self.call('snapshot')['revision'], decisionId=d['id'], answer='yes', approvedText='Approved words')
        a = self.prepare('reply', text='Approved words', commitment=True, decisionId=d['id'])
        self.call('guard', runId=self.run, attemptId=a, target=self.target, text='Approved words')
        self.call('finish', runId=self.run, attemptId=a, status='uncertain', evidence='disconnected', actualText='Approved words')
        self.call('end', runId=self.run)
        self.call('reconcile', attemptId=a, status='sent', evidence='visible message')
        self.assertEqual(next(x for x in self.call('snapshot')['decisions'] if x['id'] == d['id'])['status'], 'resolved')

    def test_reconcile_actual_auto_greeting_and_failed_send_dedup(self):
        self.begin(); self.screen(); a = self.prepare()
        self.call('finish', runId=self.run, attemptId=a, status='uncertain', evidence='disconnected', actualText='Actual platform text')
        self.call('end', runId=self.run)
        self.call('reconcile', attemptId=a, status='failed_no_send', evidence='definitely not sent')
        self.assertEqual(self.call('snapshot')['records'][0]['text'], 'Actual platform text')
        self.time.return_value += 61
        self.begin(); self.screen()
        self.assertIsInstance(self.prepare(), str)

    def test_scope_covers_records_and_decisions(self):
        self.begin(targets=['only-other'])
        self.assertProblem('OUT_OF_SCOPE', 'record', runId=self.run, target=self.target, kind='inbound', text='x')
        self.assertProblem('OUT_OF_SCOPE', 'decide', runId=self.run, target=self.target, question='x')

    def test_interview_state_survives_neutral_reply(self):
        self.begin(skill='followup', actions=['reply'])
        self.call('record', runId=self.run, kind='inbound', target=self.target, text='Interview?')
        self.call('record', runId=self.run, kind='observe', target=self.target, observed='interview_invited')
        a = self.prepare('reply', text='I will confirm availability.')
        self.call('guard', runId=self.run, attemptId=a, target=self.target, text='I will confirm availability.')
        self.call('finish', runId=self.run, attemptId=a, status='sent', evidence='visible message')
        self.assertEqual(self.call('snapshot')['counts']['interview'], 1)

    def test_duplicate_inbound_is_idempotent(self):
        self.begin(skill='followup', noSend=True)
        first = self.call('record', runId=self.run, kind='inbound', target=self.target, text='old message')
        self.time.return_value += 4 * 86400
        second = self.call('record', runId=self.run, kind='inbound', target=self.target, text='old message')
        self.assertEqual(first['result']['id'], second['result']['id'])
        self.assertEqual(len(self.call('snapshot')['events']), 1)
        self.assertEqual(first['result']['ts'], second['result']['ts'])

    def test_history_import_is_chronological_and_idempotent_in_no_send_run(self):
        self.call('stage_resume', source=str(self.resume))
        self.begin(skill='followup', noSend=True, maxActions=0)
        first = self.historical_message('greet', 'first', 9)
        reply = self.historical_message('inbound', 'reply', 5, at='2027-01-10T10:00:00+08:00')
        latest = self.historical_message('outbound', 'latest', 4, text='  Synthetic outgoing\nmessage  ')
        saved = self.import_history(latest, first, reply)
        self.assertEqual(saved['result'], {'imported': 3, 'updated': 0, 'unchanged': 0})
        self.assertEqual(self.import_history(first, latest, reply), {
            'revision': saved['revision'], 'result': {'imported': 0, 'updated': 0, 'unchanged': 3}})
        snapshot = self.call('snapshot')
        record = snapshot['records'][0]
        self.assertEqual(snapshot['attempts'], [])
        self.assertFalse(snapshot['configured'])
        self.assertEqual(record['status'], 'waiting')
        self.assertEqual(record['text'], latest['text'])
        self.assertEqual([row['messageKey'] for row in record['history']], ['first', 'reply', 'latest'])
        self.assertEqual(record['history'][1]['at'], '2027-01-10T02:00:00Z')
        self.assertEqual(record['history'][1]['importedAt'], core.stamp(self.time.return_value))

    def test_history_import_rejects_invalid_data_without_partial_writes(self):
        self.begin(skill='followup', noSend=True, targets=[self.target['threadKey']])
        message = self.historical_message('outbound', 'first', 4)
        args = dict(runId=self.run, evidence='Synthetic evidence', messages=[message])
        self.assertProblem('OUT_OF_SCOPE', 'import_history', target=dict(self.target, threadKey='other'), **args)
        self.assertProblem('ACCOUNT_MISMATCH', 'import_history', target=dict(self.target, account='other'), **args)
        before = self.call('snapshot')
        for at in ('2026-11-01T09:00:00', '2026-02-30T09:00:00Z', '2099-01-01T00:00:00Z'):
            self.assertProblem('INVALID_MESSAGE_TIME', 'import_history', **{
                **args, 'target': self.target, 'messages': [message, dict(message, messageKey='bad', at=at)]})
        for conflict in (dict(message, messageKey='other'), dict(message, text='different')):
            self.assertProblem('HISTORY_CONFLICT', 'import_history', **{
                **args, 'target': self.target, 'messages': [message, conflict]})
        self.assertEqual(self.call('snapshot'), before)

    def test_history_import_backfills_existing_messages_and_counts_each_nudge_once(self):
        self.begin(skill='followup', actions=['nudge'])
        inbound = self.call('record', runId=self.run, target=self.target, kind='inbound',
                            text='Old summary', messageKey='inbound')['result']
        real_inbound = self.historical_message('inbound', 'inbound', 10)
        self.assertEqual(self.import_history(real_inbound)['result']['updated'], 1)
        reread = self.call('record', runId=self.run, target=self.target, kind='inbound',
                           text='Old summary', messageKey='inbound')['result']
        self.assertEqual((reread['id'], reread['at']), (inbound['id'], real_inbound['at']))
        self.import_history(self.historical_message('reply', 'original-reply', 8))
        attempt = self.prepare('nudge', text='Synthetic sent follow-up')
        self.call('guard', runId=self.run, attemptId=attempt, target=self.target, text='Synthetic sent follow-up')
        self.call('finish', runId=self.run, attemptId=attempt, status='sent', evidence='Synthetic sent bubble')
        self.call('end', runId=self.run)
        before = self.call('snapshot')
        sent = before['records'][0]['history'][-1]
        old_ts = sent['at']
        self.time.return_value += 4 * 86400
        self.begin(skill='followup', actions=['nudge'])
        existing = self.historical_message('nudge', 'already-sent', 4, at=old_ts, eventId=sent['id'], text=sent['text'])
        self.assertEqual(self.import_history(existing)['result']['updated'], 1)
        self.assertEqual(self.import_history(existing)['result']['unchanged'], 1)
        self.assertEqual(self.call('snapshot')['attempts'], before['attempts'])
        self.import_history(self.historical_message('nudge', 'manually-sent', 7))
        self.assertIsInstance(self.prepare('nudge'), str)

    def test_nudge_uses_original_time_and_same_time_message_order(self):
        self.begin(skill='followup', actions=['nudge'])
        first = self.historical_message('nudge', 'first', 8)
        second = self.historical_message('nudge', 'second', 6)
        self.import_history(second, first)
        self.import_history(self.historical_message('inbound', 'earlier-reply', 9))
        self.import_history(self.historical_message('inbound', 'later-reply', 6, order=1))
        self.assertProblem('NOT_WAITING', 'prepare', runId=self.run, target=self.target, kind='nudge', text='Blocked')
        self.import_history(self.historical_message('outbound', 'recent-outgoing', 2))

        self.assertIsInstance(self.prepare('nudge'), str)

    def test_guard_rechecks_nudge_after_history_import(self):
        self.begin(skill='followup', actions=['nudge'])
        self.import_history(self.historical_message('greet', 'manual-greeting', 4))
        attempt = self.prepare('nudge', text='Synthetic follow-up')
        self.import_history(self.historical_message('inbound', 'recent-reply', 2))
        self.assertProblem('NOT_WAITING', 'guard', runId=self.run, attemptId=attempt,
                           target=self.target, text='Synthetic follow-up')

    def test_revoking_approval_invalidates_prepared_send(self):
        self.begin(skill='followup', actions=['reply'])
        self.call('record', runId=self.run, kind='inbound', target=self.target, text='Interview?')
        d = self.call('decide', runId=self.run, target=self.target, question='Interview?')['result']
        self.call('answer', revision=self.call('snapshot')['revision'], decisionId=d['id'], answer='yes', approvedText='Approved words')
        a = self.prepare('reply', text='Approved words', commitment=True, decisionId=d['id'])
        self.call('pause', paused=True)
        self.call('answer', revision=self.call('snapshot')['revision'], decisionId=d['id'], answer='Cancel that approval', approvedText='')
        self.call('pause', paused=False)
        self.assertProblem('DECISION_CHANGED', 'guard', runId=self.run, attemptId=a, target=self.target, text='Approved words')

    def test_damaged_database_is_not_empty_workspace(self):
        self.root.mkdir(); (self.root / 'job-mate.sqlite3').write_bytes(b'broken')
        with self.assertRaises(sqlite3.DatabaseError): self.call('snapshot')
        self.assertEqual((self.root / 'job-mate.sqlite3').read_bytes(), b'broken')

    def test_unrecognized_database_format_is_not_modified(self):
        self.setup_profile()
        path = self.root / 'job-mate.sqlite3'
        with sqlite3.connect(path) as db:
            db.execute('UPDATE workspace SET data=?', (json.dumps({'schemaVersion': -1}),))
        before = path.read_bytes()
        self.assertProblem('VERSION_MISMATCH', 'configure', revision=0, profile=self.profile)
        self.assertEqual(path.read_bytes(), before)

    def test_concurrent_configuration_only_one_revision_wins(self):
        self.setup_profile()
        def write():
            cmd = [sys.executable, str(ROOT / 'scripts/job_mate.py'), '--workspace', str(self.root)]
            return json.loads(subprocess.run(cmd, input=json.dumps(dict(op='configure', revision=2, profile=self.profile)), text=True, capture_output=True).stdout)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: write(), range(2)))
        self.assertEqual(sum(x['ok'] for x in outcomes), 1)
        self.assertEqual(self.call('snapshot')['revision'], 3)

    def test_single_skill_works_outside_repository(self):
        subprocess.run([sys.executable, str(ROOT / 'scripts/build.py'), '--out', str(self.base)], check=True, capture_output=True)
        dest = self.base / 'job-mate'
        result = subprocess.run([sys.executable, str(dest / 'scripts/job_mate.py'), '--workspace', str(self.base / 'unused')], input='{"op":"snapshot"}', text=True, capture_output=True)
        self.assertTrue(json.loads(result.stdout)['ok'])


if __name__ == '__main__': unittest.main()
