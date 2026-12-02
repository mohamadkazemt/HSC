from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TransactionTestCase

from rubika_bot.models import LeaveRequestState, RubikaUser
from rubika_bot.services import RubikaBotEngine


class LeaveConfirmationTests(TransactionTestCase):
    """Presses of the "confirm" button must never surface a raw KeyError.

    Regression: once a leave request is saved the state is reset (``data = {}``)
    while the summary message and its confirm button stay in the chat.  Pressing
    it again hit ``data['date']`` and the user received a raw ``'date'`` error.
    """

    def setUp(self):
        self.django_user = User.objects.create_user(username="leave-user", password="x")
        self.rubika_user = RubikaUser.objects.create(chat_id="chat-1", user=self.django_user)
        self.engine = RubikaBotEngine(client=object())
        self.engine._send_text_message = AsyncMock()

    def _confirm(self):
        async_to_sync(self.engine._handle_leave_confirmation)(
            "chat-1", self.rubika_user, "confirm_leave"
        )

    def _sent_text(self):
        self.engine._send_text_message.assert_awaited_once()
        return self.engine._send_text_message.await_args.args[1]

    def test_confirm_on_reset_state_reports_expiry_without_crashing(self):
        state = LeaveRequestState.objects.create(
            rubika_user=self.rubika_user, step="confirm", data={}
        )

        self._confirm()

        state.refresh_from_db()
        self.assertEqual(state.step, "idle")
        self.assertEqual(state.data, {})
        message = self._sent_text()
        self.assertIn("منقضی", message)
        self.assertNotIn("'date'", message)

    def test_confirm_with_invalid_date_reports_expiry_without_crashing(self):
        state = LeaveRequestState.objects.create(
            rubika_user=self.rubika_user,
            step="confirm",
            data={"date": "not-a-date", "leave_type": "regular", "shift_type": "day"},
        )

        self._confirm()

        state.refresh_from_db()
        self.assertEqual(state.step, "idle")
        self.assertIn("نامعتبر", self._sent_text())

    def test_duplicate_report_returns_validation_message_without_traceback(self):
        from accounts.models import UserProfile

        UserProfile.objects.create(user=self.django_user)
        LeaveRequestState.objects.create(
            rubika_user=self.rubika_user,
            step="confirm",
            data={"date": "2026-10-22", "leave_type": "regular", "shift_type": "day"},
        )

        with patch(
            "leave_reports.registration_window.validate_submission_date", return_value=None
        ), patch(
            "leave_reports.models.ShiftReport.save",
            side_effect=ValidationError({"__all__": ["قبلاً گزارش ثبت شده است."]}),
        ), self.assertLogs("rubika_bot.services", level="WARNING") as logs:
            self._confirm()

        message = self._sent_text()
        self.assertIn("قبلاً گزارش ثبت شده است.", message)
        self.assertNotIn("__all__", message)
        self.assertTrue(any("Leave request rejected by validation" in line for line in logs.output))


class SickLeaveMedicalDocumentTests(TransactionTestCase):
    """Tests for mandatory sick leave slip photo in the Rubika bot."""

    def setUp(self):
        self.django_user = User.objects.create_user(username="sick-user", password="x")
        self.rubika_user = RubikaUser.objects.create(chat_id="chat-sick", user=self.django_user)
        self.engine = RubikaBotEngine(client=object())
        self.engine._send_text_message = AsyncMock()

    def test_shift_selection_for_sick_leave_asks_for_medical_document(self):
        state = LeaveRequestState.objects.create(
            rubika_user=self.rubika_user,
            step="shift_type",
            data={"leave_type": "sick_leave", "date": "2026-10-22"},
        )

        async_to_sync(self.engine._handle_shift_type_selection)(
            "chat-sick", self.rubika_user, "shifttype_day"
        )

        state.refresh_from_db()
        self.assertEqual(state.step, "medical_document")
        msg = self.engine._send_text_message.await_args.args[1]
        self.assertIn("الزامی", msg)

    def test_text_in_medical_document_step_does_not_skip(self):
        state = LeaveRequestState.objects.create(
            rubika_user=self.rubika_user,
            step="medical_document",
            data={"leave_type": "sick_leave", "date": "2026-10-22", "shift_type": "day"},
        )

        async_to_sync(self.engine._handle_leave_request_input)(
            "chat-sick", self.rubika_user, "skip", state
        )

        state.refresh_from_db()
        self.assertEqual(state.step, "medical_document")
        msg = self.engine._send_text_message.await_args.args[1]
        self.assertIn("الزامی", msg)

    def test_photo_message_in_medical_document_step_advances_to_description(self):
        state = LeaveRequestState.objects.create(
            rubika_user=self.rubika_user,
            step="medical_document",
            data={"leave_type": "sick_leave", "date": "2026-10-22", "shift_type": "day"},
        )

        with patch.object(
            self.engine, "_download_photo", new=AsyncMock(return_value="leave_medical_docs/test.jpg")
        ):
            async_to_sync(self.engine._handle_photo_message)(
                "chat-sick", self.rubika_user, object(), {}
            )

        state.refresh_from_db()
        self.assertEqual(state.step, "description")
        self.assertEqual(state.data.get("medical_document_path"), "leave_medical_docs/test.jpg")

    def test_photo_message_download_failure_keeps_medical_document_step(self):
        state = LeaveRequestState.objects.create(
            rubika_user=self.rubika_user,
            step="medical_document",
            data={"leave_type": "sick_leave", "date": "2026-10-22", "shift_type": "day"},
        )

        with patch.object(self.engine, "_download_photo", new=AsyncMock(return_value=None)):
            async_to_sync(self.engine._handle_photo_message)(
                "chat-sick", self.rubika_user, object(), {}
            )

        state.refresh_from_db()
        self.assertEqual(state.step, "medical_document")
        self.assertNotIn("medical_document_path", state.data)

    def test_download_photo_keeps_downloaded_bytes_and_returns_relative_path(self):
        import os
        import tempfile
        from types import SimpleNamespace
        from django.test import override_settings

        async def fake_download_file(file_id, save_as):
            with open(save_as, "wb") as f:
                f.write(b"fake-jpeg-bytes")
            return save_as

        self.engine.client = SimpleNamespace(download_file=fake_download_file)
        msg = SimpleNamespace(file=SimpleNamespace(file_id="f123", file_name="slip.jpg", access_hash_rec="h1"))

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=tmpdir):
            rel_path = async_to_sync(self.engine._download_photo)("chat-sick", msg, {})
            self.assertIsNotNone(rel_path)
            self.assertTrue(rel_path.startswith("leave_medical_docs"))
            abs_path = os.path.join(tmpdir, rel_path)
            self.assertTrue(os.path.exists(abs_path))
            with open(abs_path, "rb") as f:
                self.assertEqual(f.read(), b"fake-jpeg-bytes")

    def test_save_sick_leave_without_medical_document_is_rejected(self):
        from accounts.models import UserProfile

        UserProfile.objects.create(user=self.django_user)
        state = LeaveRequestState.objects.create(
            rubika_user=self.rubika_user,
            step="confirm",
            data={"date": "2026-10-22", "leave_type": "sick_leave", "shift_type": "day"},
        )

        async_to_sync(self.engine._handle_leave_confirmation)(
            "chat-sick", self.rubika_user, "confirm_leave"
        )

        msg = self.engine._send_text_message.await_args.args[1]
        self.assertIn("الزامی", msg)
        state.refresh_from_db()
        self.assertEqual(state.step, "confirm")

    def test_save_sick_leave_with_medical_document_succeeds(self):
        import os
        import tempfile
        from accounts.models import UserProfile
        from django.test import override_settings
        from leave_reports.models import ShiftReport

        UserProfile.objects.create(user=self.django_user)
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=tmpdir):
            docs_dir = os.path.join(tmpdir, "leave_medical_docs")
            os.makedirs(docs_dir, exist_ok=True)
            rel_path = os.path.join("leave_medical_docs", "slip.jpg")
            with open(os.path.join(tmpdir, rel_path), "wb") as f:
                f.write(b"valid-image-data")

            state = LeaveRequestState.objects.create(
                rubika_user=self.rubika_user,
                step="confirm",
                data={
                    "date": "2026-10-22",
                    "leave_type": "sick_leave",
                    "shift_type": "day",
                    "medical_document_path": rel_path,
                },
            )

            with patch(
                "leave_reports.registration_window.validate_submission_date", return_value=None
            ):
                async_to_sync(self.engine._handle_leave_confirmation)(
                    "chat-sick", self.rubika_user, "confirm_leave"
                )

            report = ShiftReport.objects.get(user=self.django_user)
            self.assertEqual(report.leave_type, "sick_leave")
            self.assertTrue(bool(report.medical_document))
            state.refresh_from_db()
            self.assertEqual(state.step, "idle")

    def test_voice_sick_leave_confirm_requires_medical_document_first(self):
        state = LeaveRequestState.objects.create(
            rubika_user=self.rubika_user,
            step="voice_confirm",
            data={"leave_type": "sick_leave", "date": "2026-10-22", "shift_type": "day"},
        )

        async_to_sync(self.engine._handle_voice_leave_confirm)("chat-sick", self.rubika_user)

        state.refresh_from_db()
        self.assertEqual(state.step, "medical_document")
        self.assertTrue(state.data.get("from_voice"))

        with patch.object(
            self.engine, "_download_photo", new=AsyncMock(return_value="leave_medical_docs/v.jpg")
        ):
            async_to_sync(self.engine._handle_photo_message)(
                "chat-sick", self.rubika_user, object(), {}
            )

        state.refresh_from_db()
        self.assertEqual(state.step, "confirm")
        self.assertFalse(state.data.get("from_voice", False))
        self.assertEqual(state.data.get("medical_document_path"), "leave_medical_docs/v.jpg")
