from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from accounts.models import UserProfile
from rubika_bot.models import RubikaUser, SecurityRegulationBotState
from rubika_bot.security_regulations_handler import (
    _record_rubika_ack,
    _start_exam_state,
    _submit_exam_answer,
)
from security_regulations.models import (
    RegulationAcknowledgment,
    RegulationExamAttempt,
    SecurityDocument,
)


class RubikaSecurityRegulationsFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_security_regulations', verbosity=0)

    def setUp(self):
        self.user = User.objects.create_user(
            username='rubika_emp',
            password='password123',
            first_name='مهدی',
            last_name='حسینی',
        )
        UserProfile.objects.update_or_create(
            user=self.user,
            defaults={
                'personnel_code': '2055',
                'national_code': '0011223344',
            },
        )
        self.rubika_user = RubikaUser.objects.create(
            chat_id='test_chat_sec_1',
            user=self.user,
        )
        self.doc = SecurityDocument.objects.get(slug='staffing-security-rules')

    def test_rubika_exam_requires_ack_then_records_unified_attempt(self):
        # 1. Cannot start exam before acknowledging
        res = _start_exam_state(self.rubika_user, self.doc.id)
        self.assertEqual(res['error'], 'need_ack')

        # 2. Record read acknowledgment via Rubika
        summary, created = _record_rubika_ack(self.user, self.doc.id)
        self.assertTrue(created)
        ack = RegulationAcknowledgment.objects.get(user=self.user, document=self.doc)
        self.assertEqual(ack.source, 'rubika')
        self.assertEqual(ack.personnel_code_snapshot, '2055')

        # Second ack is idempotent
        _, created_again = _record_rubika_ack(self.user, self.doc.id)
        self.assertFalse(created_again)

        # 3. Start exam and answer all questions correctly step-by-step
        start_res = _start_exam_state(self.rubika_user, self.doc.id)
        self.assertIsNone(start_res['error'])
        total = start_res['total']
        self.assertEqual(total, 5)

        q = start_res['question']
        for step in range(total):
            ans_res = _submit_exam_answer(self.rubika_user, q.id, q.correct_option)
            self.assertIsNone(ans_res['error'])
            if step < total - 1:
                self.assertFalse(ans_res['finished'])
                q = ans_res['question']
            else:
                self.assertTrue(ans_res['finished'])
                attempt = ans_res['attempt']

        # 4. Verify database record matches web schema and state is reset
        self.assertTrue(attempt.passed)
        self.assertEqual(attempt.score_percent, 100)
        self.assertEqual(attempt.personnel_code_snapshot, '2055')
        self.assertEqual(RegulationExamAttempt.objects.filter(user=self.user, document=self.doc).count(), 1)

        state = SecurityRegulationBotState.objects.get(rubika_user=self.rubika_user)
        self.assertFalse(state.is_active)
        self.assertEqual(state.document_slug, '')
