# rubika_bot/services.py

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from concurrent.futures import Future
from typing import Any, Awaitable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from asgiref.sync import async_to_sync
from django.conf import settings
from django.db import close_old_connections, connections
from django.utils import timezone

# rubpy's sync.py calls asyncio.get_event_loop() at import time. On Python
# 3.14 that raises when no loop exists on the current thread (e.g. sync
# workers), which is why nest_asyncio was previously applied here. Instead of
# that monkeypatch (which breaks asyncio.timeout/aiohttp on Python 3.14),
# just install a placeholder main-thread loop so the import succeeds.
try:
    asyncio.get_running_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from rubpy.bot.enums import ButtonTypeEnum
from rubpy.bot.models import InlineMessage, Keypad, KeypadRow, Message, MessageId, Update
from rubpy.bot.bot import BotClient
from rubpy.exceptions import APIException

try:
    from aiohttp_socks import ProxyConnector
except ImportError:  # pragma: no cover - only when extra dependency missing
    ProxyConnector = None  # type: ignore[assignment]

from .constants import BOT_REQUEST_TIMEOUT
from .db import database_sync_to_async
from .models import RubikaBotSettings, RubikaConnectionCode, RubikaUser, WebhookLog

logger = logging.getLogger(__name__)

# How long a caller waits for the dedicated RubPy event loop thread to finish
# starting up before treating the service as unavailable.
LOOP_STARTUP_TIMEOUT_SECONDS = 5.0


def _sync_db(func):
    """Run a sync DB function in the thread-sensitive executor, refreshing
    stale PostgreSQL connections before/after execution.

    A dedicated event-loop thread owns its own DB connection. When PostgreSQL
    restarts (or a connection goes stale), Django's connection wrapper still
    holds a closed psycopg2 object and raises InterfaceError on next use.
    Closing old connections right before/after the call forces a reconnect.
    """
    return database_sync_to_async(func)


# All synchronous ORM callbacks in this module use the same bounded wrapper.
sync_to_async = database_sync_to_async

# ---------------------------------------------------------------------------
# Undo rubpy.sync's wrapping of BotClient methods.
#
# rubpy.sync.wrap_methods() replaces every public coroutine on BotClient with
# a sync wrapper that captures the event-loop reference at import time.  The
# wrapper redirects coroutines to that captured loop, but our async helpers
# run on a dedicated event-loop thread — so the coroutine ends up on the
# wrong loop, causing aiohttp to see a mismatched session/running loop.
# ---------------------------------------------------------------------------
from rubpy.bot.bot import BotClient as _BotClient
for _attr_name in dir(_BotClient):
    _method = getattr(_BotClient, _attr_name, None)
    if callable(_method) and hasattr(_method, "__wrapped__"):
        setattr(_BotClient, _attr_name, _method.__wrapped__)

# Helper functions remain the same
def _safe_str(value: Any) -> str:
    return "" if value is None else str(value)


def normalize_digits(text: str) -> str:
    """
    تبدیل اعداد فارسی (۰-۹) و عربی (٠-٩) به انگلیسی (0-9)
    
    Args:
        text: متن ورودی که ممکن است شامل اعداد فارسی یا عربی باشد
    
    Returns:
        متن با اعداد انگلیسی
    
    Examples:
        >>> normalize_digits("۱۴۰۳/۰۹/۱۵")
        "1403/09/15"
        >>> normalize_digits("۰۹۱۲۳۴۵۶۷۸۹")
        "09123456789"
        >>> normalize_digits("٠٩١٢٣٤٥٦٧٨٩")
        "09123456789"
    """
    if not text:
        return text
    
    # اعداد فارسی
    persian_digits = '۰۱۲۳۴۵۶۷۸۹'
    # اعداد عربی
    arabic_digits = '٠١٢٣٤٥٦٧٨٩'
    # اعداد انگلیسی
    english_digits = '0123456789'
    
    # ساخت جدول ترجمه
    translation_table = str.maketrans(
        persian_digits + arabic_digits,
        english_digits + english_digits
    )
    
    return text.translate(translation_table)


def _extract_button_id(message: Optional[Message]) -> Optional[str]:
    # ... (این تابع بدون تغییر باقی می‌ماند) ...
    if not message or not message.aux_data:
        return None
    aux = message.aux_data
    if isinstance(aux, dict):
        button_id = aux.get("button_id")
        if not button_id:
            for value in aux.values():
                if isinstance(value, dict) and value.get("button_id"):
                    return str(value["button_id"])
        return _safe_str(button_id) or None
    try:
        return _safe_str(getattr(aux, 'button_id', None))
    except AttributeError:
        return None


class RubikaBotEngine:
    def __init__(self, client: BotClient):
        self.client = client

    # --- ASYNC REFACTORED METHODS ---

    async def handle_update(self, update: Update) -> None:
        message = update.new_message or update.updated_message
        if not message:
            return
        chat_id = _safe_str(update.chat_id)
        raw_payload = getattr(update, "_raw_payload", {})
        rubika_user = await self._ensure_profile(chat_id, message, raw_payload)
        button_id = _extract_button_id(message)
        text = (message.text or "").strip()
        
        # Log all incoming messages for debugging

        # --- تشخیص نوع پیام: صوتی، عکس/فایل، یا متن ---
        has_voice = False
        has_photo = False
        file_inline_data = None

        # استخراج اطلاعات پیام از raw_payload
        # ساختار واقعی webhook روبیکا:
        # raw_payload = {"update": {"type": "NewMessage", "chat_id": "...", "new_message": {type: "FileInline", ...}}}
        # سطح پیام: type = "FileInline" (برای فایل‌ها) / "Text" (برای متن)
        # سطح file_inline: type = "Voice" / "Image" / "Video" / "Music" / ...
        raw_msg_data = {}
        if raw_payload:
            # اولویت: update > new_message (ساختار اصلی webhook)
            update_data = raw_payload.get('update', {})
            raw_msg_data = update_data.get('new_message', {})
            # fallback: ساختار قدیمی (legacy)
            if not raw_msg_data:
                raw_msg_data = raw_payload.get('message', {})

        raw_msg_type = raw_msg_data.get('type') if isinstance(raw_msg_data, dict) else None

        # تشخیص file_inline از raw_payload (چون rubpy DictLike کلیدهای ناشناخته را حذف می‌کند)
        raw_file_inline = None
        if isinstance(raw_msg_data, dict):
            raw_file_inline = (
                raw_msg_data.get('file_inline')
                or raw_msg_data.get('file')
                or raw_msg_data.get('media')
            )

        # سطح file_inline.type مقدار دقیق نوع فایل را مشخص می‌کند
        raw_file_type = None
        if isinstance(raw_file_inline, dict):
            raw_file_type = raw_file_inline.get('type')
        elif hasattr(raw_file_inline, 'type'):
            raw_file_type = raw_file_inline.type

        logger.debug(
            "Raw payload analysis for chat %s: raw_msg_type=%s, raw_file_type=%s, "
            "has_file_inline=%s, message.file=%s",
            chat_id, raw_msg_type, raw_file_type,
            raw_file_inline is not None,
            bool(getattr(message, 'file', None)),
        )
        print(f"[RUBIKA_BOT] handle_update: chat_id={chat_id}, has_button={bool(button_id)}, has_text={bool(text)}, raw_msg_type={raw_msg_type}, raw_file_type={raw_file_type}", flush=True)
        # Debug: dump raw_payload structure to find the correct path to file_inline
        if raw_payload:
            _ru = raw_payload.get('update', {})
            _nm = _ru.get('new_message', {})
            _fi = _nm.get('file_inline') if isinstance(_nm, dict) else None
            print(f"[RUBIKA_BOT] DEBUG raw_payload: update_keys={list(_ru.keys()) if isinstance(_ru, dict) else type(_ru)}, new_message_keys={list(_nm.keys()) if isinstance(_nm, dict) and _nm else type(_nm)}, file_inline={_fi is not None}, msg_keys={list(_nm.keys())[:15] if isinstance(_nm, dict) and _nm else 'N/A'}", flush=True)
        else:
            print(f"[RUBIKA_BOT] DEBUG raw_payload: EMPTY/None", flush=True)

        # بررسی پیام صوتی
        # روش ۱: file_inline.type == 'Voice' در raw_payload (دقیق‌ترین روش)
        if raw_file_type in ('Voice', 'Audio'):
            has_voice = True
            file_inline_data = raw_file_inline
        # روش ۲: بررسی از طریق rubpy Message (اگر file_inline به درستی parse شده باشد)
        elif hasattr(message, 'file_inline') and message.file_inline:
            if getattr(message.file_inline, 'type', None) in ('Voice', 'Audio'):
                has_voice = True
                file_inline_data = message.file_inline
        # روش ۳: بررسی از طریق rubpy filter voice (تشخیص OGG)
        elif raw_msg_type in ('FileInline', 'FileInlineCaption') and raw_file_inline:
            file_name = None
            if isinstance(raw_file_inline, dict):
                file_name = raw_file_inline.get('file_name', '')
            elif hasattr(raw_file_inline, 'file_name'):
                file_name = raw_file_inline.file_name
            if file_name and file_name.lower().endswith('.ogg'):
                has_voice = True
                file_inline_data = raw_file_inline
        # روش ۴: بررسی message.file برای فایل‌های .ogg (وقتی raw_payload ساختار مورد انتظار ندارد)
        elif hasattr(message, 'file') and message.file:
            _fn = getattr(message.file, 'file_name', None) or ''
            print(f"[RUBIKA_BOT] Method 4 check: file_name={_fn}", flush=True)
            if _fn.lower().endswith('.ogg'):
                has_voice = True
                file_inline_data = message.file

        # بررسی پیام تصویری/فایل (فقط اگر صوتی نیست)
        if not has_voice:
            if hasattr(message, 'file') and message.file:
                has_photo = True
                file_inline_data = message.file
            elif hasattr(message, 'file_inline') and message.file_inline:
                has_photo = True
                file_inline_data = message.file_inline
            
            if not has_photo and raw_file_inline:
                has_photo = True
                file_inline_data = raw_file_inline
            
            if not has_photo and raw_msg_type in ('Image', 'Photo', 'File', 'Video'):
                has_photo = True
                file_inline_data = raw_file_inline or raw_msg_data

        # Log for debugging
        if has_voice:
            logger.info(f"Voice message detected for chat {chat_id}, file_type: {raw_file_type}")
            print(f"[RUBIKA_BOT] Voice detected for chat {chat_id}, file_type: {raw_file_type}", flush=True)
        elif has_photo:
            logger.info(f"Photo detected for chat {chat_id}")
            print(f"[RUBIKA_BOT] Photo detected for chat {chat_id}", flush=True)

        # مسیردهی پیام‌ها
        if button_id:
            await self._handle_button(chat_id, button_id, rubika_user)
        elif has_voice:
            # پردازش پیام صوتی (مرخصی صوتی با Gemini)
            logger.info(f"Voice detected, handling voice message for chat {chat_id}")
            await self._handle_voice_message(chat_id, rubika_user, message, raw_payload)
        elif has_photo:
            # Handle photo/image in leave request flow
            logger.info(f"Photo detected, handling photo message for chat {chat_id}")
            await self._handle_photo_message(chat_id, rubika_user, message, raw_payload)
        elif text.startswith("/"):
            await self._handle_command(chat_id, text, rubika_user)
        elif text:
            await self._handle_plain_text(chat_id, text, rubika_user)
        else:
            # If no text and no photo detected, check if user is in medical_document step
            logger.debug(f"Message with no text/photo/button for chat {chat_id}, raw_payload keys: {list(raw_payload.keys()) if raw_payload else 'None'}")

            @_sync_db
            def check_medical_step():
                from rubika_bot.models import LeaveRequestState
                try:
                    state = LeaveRequestState.objects.get(rubika_user=rubika_user)
                    return state.step == 'medical_document'
                except LeaveRequestState.DoesNotExist:
                    return False

            if await check_medical_step():
                logger.info(f"No photo detected by payload heuristics, but user is in medical_document step for chat {chat_id}")
                await self._handle_photo_message(chat_id, rubika_user, message, raw_payload)

    async def handle_inline(self, inline_update: InlineMessage) -> None:
        chat_id = _safe_str(inline_update.chat_id)
        button_id = None
        aux = inline_update.aux_data
        if isinstance(aux, dict):
            button_id = aux.get("button_id")
        elif hasattr(aux, "button_id"):
            button_id = aux.button_id
        if button_id:
            user = await _sync_db(RubikaUser.get_or_create_by_chat)(chat_id)
            await _sync_db(user.touch_seen)()
            await self._handle_button(chat_id, str(button_id), user)

    async def _ensure_profile(self, chat_id: str, message: Message, raw_payload: Dict[str, Any]) -> RubikaUser:
        defaults: Dict[str, Any] = {'metadata': {'raw': raw_payload}}
        first_name, last_name = self._extract_names(raw_payload, message)
        if first_name: defaults['first_name'] = first_name
        if last_name: defaults['last_name'] = last_name

        rubika_user, created = await _sync_db(RubikaUser.objects.get_or_create)(chat_id=chat_id, defaults=defaults)
        
        # Optimized: Update last_seen and other fields in a single query if needed
        if not created:
            attrs_to_update: Dict[str, Any] = {'last_seen': timezone.now()}
            if first_name and rubika_user.first_name != first_name: attrs_to_update['first_name'] = first_name
            if last_name and rubika_user.last_name != last_name: attrs_to_update['last_name'] = last_name
            if len(attrs_to_update) > 1:  # More than just last_seen
                await _sync_db(RubikaUser.objects.filter(pk=rubika_user.pk).update)(**attrs_to_update)
                for key, value in attrs_to_update.items():
                    setattr(rubika_user, key, value)
            else:
                # Only update last_seen
                await _sync_db(rubika_user.touch_seen)()
        else:
            # New user, last_seen is already set in defaults or will be set on first touch_seen
            await _sync_db(rubika_user.touch_seen)()
        return rubika_user

    def _extract_names(self, raw_payload: Dict[str, Any], message: Message) -> Tuple[Optional[str], Optional[str]]:
        # This method does not touch the DB, so it remains synchronous.
        # ... (کد این تابع بدون تغییر باقی می‌ماند) ...
        user_info = {}
        if isinstance(raw_payload, dict):
            user_info = (raw_payload.get('message', {}).get('user') or raw_payload.get('user') or {})
        first_name = user_info.get('first_name')
        last_name = user_info.get('last_name')
        if not first_name and message:
            first_name = getattr(message, 'first_name', None)
            last_name = getattr(message, 'last_name', None)
        return first_name, last_name

    async def _handle_button(self, chat_id: str, button_id: str, user: RubikaUser) -> None:
        if await self._is_gym_operator(user) and self._is_employee_only_button(button_id):
            await self._send_personnel_restricted(chat_id)
            return
        mapping = {
            'start': self._send_welcome, 'help': self._send_help, 'connect': self._handle_connect_button,
            'account': self._send_account_status,
            'disconnect': self._disconnect_user,
            'payslip': self._handle_payslip_request,
            'leave_request': self._start_leave_request,
            'voice_leave': self._start_voice_leave,
            'voice_confirm_leave': self._handle_voice_leave_confirm,
            'voice_edit_leave': self._start_voice_leave,
            'leave_inbox': self._show_leave_inbox,
            'my_leaves': self._show_my_leaves,
            'cancel_leave': self._cancel_leave_request,
            'cancel_rejection': self._cancel_rejection,
            'sms_connect': self._start_sms_connection,
            'cancel_sms_connect': self._cancel_sms_connection,
            'paste_connection_code': self._prompt_paste_connection_code,
            'gym_referrals': self._start_gym_referral,
            'gym_referral_cancel': self._cancel_gym_referral,
            'gym_referral_back_beneficiaries': self._show_gym_beneficiaries,
            'my_gym': self._start_gym_operator_panel,
            'my_dependents': self._show_my_dependents,
            'security_regs': self._show_security_regs,
            # Help sections
            'help_connect': lambda cid, u: self._show_help_section(cid, u, 'help_connect'),
            'help_leave': lambda cid, u: self._show_help_section(cid, u, 'help_leave'),
            'help_voice': lambda cid, u: self._show_help_section(cid, u, 'help_voice'),
            'help_status': lambda cid, u: self._show_help_section(cid, u, 'help_status'),
            'help_payslip': lambda cid, u: self._show_help_section(cid, u, 'help_payslip'),
            'help_inbox': lambda cid, u: self._show_help_section(cid, u, 'help_inbox'),
            'help_faq': lambda cid, u: self._show_help_section(cid, u, 'help_faq'),
        }
        handler = mapping.get(button_id.lower())
        if handler:
            await handler(chat_id, user)
        else:
            # Check if it's a payslip selection button (format: payslip_YYYY_MM)
            if button_id.startswith('payslip_'):
                await self._send_payslip_file(chat_id, user, button_id)
            # Check if it's a leave type selection button
            elif button_id.startswith('leavetype_'):
                await self._handle_leave_type_selection(chat_id, user, button_id)
            # Check if it's a shift type selection button
            elif button_id.startswith('shifttype_'):
                await self._handle_shift_type_selection(chat_id, user, button_id)
            # Check if it's a replacement selection button
            elif button_id.startswith('replacement_'):
                await self._handle_replacement_selection(chat_id, user, button_id)
            # Check if it's a replacement confirmation button
            elif button_id in ['confirm_replacement', 'reject_replacement']:
                await self._handle_replacement_selection(chat_id, user, button_id)
            # Check if it's a final confirmation button
            elif button_id in ['confirm_leave', 'edit_leave']:
                await self._handle_leave_confirmation(chat_id, user, button_id)
            # Check if it's a leave approval/rejection button (format: approve_leave_replacement_123 or reject_leave_manager_456)
            elif button_id.startswith('approve_leave_') or button_id.startswith('reject_leave_'):
                await self._handle_leave_approval_action(chat_id, user, button_id)
            elif button_id.startswith('gym_beneficiary_'):
                await self._select_gym_beneficiary(chat_id, user, button_id)
            elif button_id.startswith('gym_select_'):
                await self._select_gym(chat_id, user, button_id)
            elif button_id.startswith('gym_page_'):
                try:
                    page = int(button_id.rsplit('_', 1)[1])
                except ValueError:
                    page = 1
                await self._show_gym_choices(chat_id, user, page)
            elif button_id == 'gym_referral_confirm':
                await self._confirm_gym_referral(chat_id, user)
            elif button_id.startswith('gym_cancel_ask_'):
                await self._ask_cancel_gym_referral(chat_id, user, button_id[len('gym_cancel_ask_'):])
            elif button_id == 'gym_cancel_confirm':
                await self._confirm_cancel_gym_referral(chat_id, user)
            elif button_id.startswith('op_selgym_'):
                await self._open_operator_gym(chat_id, user, button_id[len('op_selgym_'):])
            elif button_id.startswith('op_list_'):
                await self._operator_list_referrals(chat_id, user, button_id[len('op_list_'):])
            elif button_id.startswith('op_redeem_'):
                await self._operator_ask_redeem(chat_id, user, button_id[len('op_redeem_'):])
            elif button_id.startswith('op_verify_'):
                await self._operator_ask_verify(chat_id, user, button_id[len('op_verify_'):])
            elif button_id.startswith('op_stats_'):
                await self._operator_stats(chat_id, user, button_id[len('op_stats_'):])
            elif button_id.startswith('op_cancel_'):
                await self._operator_cancel_input(chat_id, user, button_id[len('op_cancel_'):])
            elif button_id.startswith('op_back_'):
                await self._open_operator_gym(chat_id, user, button_id[len('op_back_'):])
            elif button_id.startswith('sec_'):
                from rubika_bot.security_regulations_handler import handle_security_button
                handled = await handle_security_button(self, chat_id, button_id, user, _sync_db)
                if not handled:
                    logger.debug("Unknown security button id %s for chat %s", button_id, chat_id)
            else:
                logger.debug("Unknown button id %s for chat %s", button_id, chat_id)

    async def _handle_command(self, chat_id: str, text: str, user: RubikaUser) -> None:
        parts = text.split()
        command, args = parts[0].lstrip('/').lower(), parts[1:]

        if command in {'payslip', 'leave_request', 'voice_leave', 'leave_inbox', 'my_leaves', 'cancel_leave', 'gym_referrals', 'gym_referral_cancel', 'my_dependents', 'dependents'} and await self._is_gym_operator(user):
            await self._send_personnel_restricted(chat_id)
            return

        if command in {'help', 'راهنما'}: await self._send_help(chat_id, user)
        elif command in {'account', 'status'}: await self._send_account_status(chat_id, user)
        elif command in {'my_dependents', 'dependents', 'تحت_تکفل'}: await self._show_my_dependents(chat_id, user)
        elif command in {'security_regs', 'regulations', 'مقررات'}: await self._show_security_regs(chat_id, user)
        elif command == 'connect': await self._process_connection_code(chat_id, user, args)
        elif command == 'start':
            await self._process_connection_code(chat_id, user, args) if args else await self._send_welcome(chat_id, user)
        else:
            await self._handle_plain_text(chat_id, text, user)

    async def _handle_plain_text(self, chat_id: str, text: str, user: RubikaUser) -> None:
        # Optimized: Fetch all candidate states in a single query batch
        @_sync_db
        def get_states():
            from rubika_bot.models import ConnectionRequestState, GymOperatorState, LeaveRequestState
            connection_state = None
            leave_state = None
            operator_state = None
            try:
                connection_state = ConnectionRequestState.objects.get(rubika_user=user)
            except ConnectionRequestState.DoesNotExist:
                pass
            try:
                leave_state = LeaveRequestState.objects.get(rubika_user=user)
            except LeaveRequestState.DoesNotExist:
                pass
            try:
                operator_state = GymOperatorState.objects.get(rubika_user=user)
            except GymOperatorState.DoesNotExist:
                pass
            return connection_state, leave_state, operator_state
        
        connection_state, leave_state, operator_state = await get_states()
        
        # If in leave request flow, handle accordingly (prioritized over connection flow)
        if leave_state and leave_state.step != 'idle':
            # اگر کاربر دیگر متصل نیست، فرایند مرخصی را متوقف کن و بگذار درخواستش
            # توسط فرایند اتصال (در صورت فعال بودن) یا پیام راهنما مدیریت شود.
            # در غیر این صورت ادامه فرایند با user=None باعث خطای «پروفایل یافت نشد» می‌شود.
            if not user.user:
                await _sync_db(leave_state.reset)()
                message = '⚠️ درخواست مرخصی قبلی شما به دلیل قطع اتصال حساب لغو شد.'
                await self._send_text_message(chat_id, message)
                # اجازه ادامه پردازش (اتصال SMS یا پیام راهنما) به جای return
            
            # بررسی اینکه آیا در مرحله وارد کردن دلیل رد است
            elif leave_state.step == 'rejection_reason':
                await self._process_rejection_reason(chat_id, user, text, leave_state)
                return
            else:
                await self._handle_leave_request_input(chat_id, user, text, leave_state)
                return
        
        # If in the gym-operator code input flow, handle accordingly
        if operator_state and operator_state.step in ('redeem_wait', 'verify_wait'):
            gym_id = operator_state.data.get('gym_id')
            code = text.strip()
            if code.lower() in {'انصراف', 'cancel', 'exit'}:
                await self._operator_cancel_input(chat_id, user, gym_id, silent=True)
            elif operator_state.step == 'redeem_wait':
                await self._operator_process_redeem(chat_id, user, code, gym_id)
            else:
                await self._operator_process_verify(chat_id, user, code, gym_id)
            return

        # If in SMS connection flow, handle accordingly
        if connection_state and connection_state.step != 'idle':
            await self._handle_sms_connection_input(chat_id, user, text, connection_state)
            return
        
        # Normal text handling
        lowered = text.strip().lower()
        display_name = self._display_name(user)
        
        # پاسخ به سلام و احوال‌پرسی
        if lowered.startswith('سلام') or lowered in {'hi', 'hello', 'hey', 'درود', 'salam', 'سلام علیکم'}:
            if user.user:
                reply = f'👋 سلام {display_name} عزیز!\n\n✨ چطور می‌تونم کمکت کنم؟'
            else:
                reply = f'👋 سلام {display_name} عزیز!\n\n⚠️ لطفاً ابتدا به حساب کاربری خود متصل شوید.\n\n💡 از دکمه‌های زیر استفاده کنید:'
        
        # پاسخ به سپاسگزاری
        elif lowered in {'ممنون', 'متشکرم', 'مرسی', 'thanks', 'thank you', 'تشکر'}:
            reply = f'🌟 خواهش می‌کنم {display_name}!\n\nخوشحالیم که تونستیم کمکتون کنیم. 😊'
        
        # پاسخ به خداحافظی
        elif lowered in {'خداحافظ', 'بای', 'bye', 'خدافظ', 'فعلا'}:
            reply = f'👋 خداحافظ {display_name}!\n\nموفق باشید. 🌟'
        
        # سایر پیام‌ها
        else:
            if user.user:
                reply = f'💬 پیام شما دریافت شد:\n"{text}"\n\n💡 از دکمه‌های منو برای دسترسی سریع استفاده کنید.'
            else:
                reply = f'💬 پیام شما دریافت شد:\n"{text}"\n\n⚠️ برای استفاده از امکانات ربات، لطفاً ابتدا وصل شوید.'
        
        buttons = self._build_command_keyboard(connected=bool(user.user), operator=await self._is_gym_operator(user))
        await self._send_text_message(chat_id, reply, buttons)

    async def _send_welcome(self, chat_id: str, user: RubikaUser) -> None:
        """ارسال پیام خوش‌آمدگویی با اطلاعات کامل کاربر"""
        display_name = self._display_name(user)
        is_operator = False
        
        if user.user:
            is_operator = await self._is_gym_operator(user)
            # دریافت اطلاعات کامل کاربر
            @_sync_db
            def get_user_info():
                from accounts.models import UserProfile
                try:
                    profile = UserProfile.objects.select_related('position', 'section').get(user=user.user)
                    
                    # نام کامل
                    full_name = user.user.get_full_name()
                    if not full_name:
                        full_name = user.user.username
                    
                    # کد پرسنلی
                    personnel_code = profile.personnel_code or 'نامشخص'
                    
                    # سمت
                    position = profile.position.name if profile.position else None
                    
                    # بخش
                    section = profile.section.name if profile.section else None
                    
                    return {
                        'full_name': full_name,
                        'personnel_code': personnel_code,
                        'position': position,
                        'section': section,
                    }
                except UserProfile.DoesNotExist:
                    return {
                        'full_name': user.user.get_full_name() or user.user.username,
                        'personnel_code': None,
                        'position': None,
                        'section': None,
                    }
            
            user_info = await get_user_info()
            
            if is_operator:
                # پیام خوش‌آمدگویی برای اپراتور باشگاه (بدون بخش‌های پرسنلی)
                message_lines = [
                    f'👋 سلام {user_info["full_name"]} عزیز!',
                    '',
                    '✅ شما به حساب خود متصل هستید.',
                    '',
                    '🏢 شما مدیر باشگاه هستید؛ از منوی زیر می‌توانید:',
                    '   • مشاهده و مدیریت معرفی‌نامه‌ها',
                    '   • ثبت مراجعه حضوری',
                    '   • بررسی اعتبار معرفی‌نامه',
                    '',
                    '👇 دکمه مورد نظر را انتخاب کنید:'
                ]
            else:
                # ساخت پیام خوش‌آمدگویی با اطلاعات کامل پرسنل
                message_lines = [
                    f'👋 سلام {user_info["full_name"]} عزیز!',
                ]
                
                # اضافه کردن کد پرسنلی اگر موجود باشد
                if user_info['personnel_code']:
                    message_lines.append(f'🆔 کد پرسنلی: {user_info["personnel_code"]}')
                
                # اضافه کردن سمت و بخش اگر موجود باشد
                if user_info['position'] or user_info['section']:
                    info_parts = []
                    if user_info['position']:
                        info_parts.append(f'💼 {user_info["position"]}')
                    if user_info['section']:
                        info_parts.append(f'🏢 {user_info["section"]}')
                    message_lines.append(' | '.join(info_parts))
                
                message_lines.extend([
                    '',
                    '✅ شما به حساب خود متصل هستید.',
                    '',
                    '🎯 از منوی زیر می‌توانید:',
                    '   💰 فیش حقوقی دریافت کنید',
                    '   🏖️ درخواست مرخصی ثبت کنید',
                    '   👤 اطلاعات حساب را مشاهده کنید',
                    '',
                    '👇 دکمه مورد نظر را انتخاب کنید:'
                ])
        else:
            # پیام خوش‌آمدگویی برای کاربر غیر متصل
            message_lines = [
                f'👋 سلام {display_name} عزیز!',
                '',
                '🤖 به ربات خوش آمدید!',
                '',
                '⚠️ برای استفاده از امکانات ربات، ابتدا باید به حساب کاربری خود متصل شوید.',
                '',
                '🔗 دو روش برای اتصال:',
                '   1️⃣ اتصال با کد (از پنل وب)',
                '   2️⃣ اتصال با پیامک (احراز هویت)',
                '',
                '👇 یکی از روش‌های زیر را انتخاب کنید:'
            ]
        
        buttons = self._build_command_keyboard(connected=bool(user.user), operator=is_operator)
        await self._send_text_message(chat_id, '\n'.join(message_lines), buttons)

    async def _send_help(self, chat_id: str, user: RubikaUser) -> None:
        """نمایش منوی راهنما با دسته‌بندی"""
        message = (
            '📚 راهنمای جامع ربات HSC\n\n'
            'سلام! 👋\n'
            'من ربات هوشمند سیستم مدیریت مرخصی و فیش حقوقی هستم.\n\n'
            'از دکمه‌های زیر بخش مورد نظر خود را انتخاب کنید:'
        )
        
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[
                self._button('help_connect', '🔗 اتصال حساب'),
                self._button('help_leave', '🏖️ درخواست مرخصی'),
            ]),
            KeypadRow(buttons=[
                self._button('help_voice', '🎙️ مرخصی صوتی'),
                self._button('help_status', '📊 وضعیت درخواست'),
            ]),
            KeypadRow(buttons=[
                self._button('help_payslip', '💰 فیش حقوقی'),
                self._button('help_inbox', '📋 کارتابل مرخصی'),
            ]),
            KeypadRow(buttons=[
                self._button('help_faq', '❓ سوالات متداول'),
                self._button('start', '🏠 منوی اصلی'),
            ]),
        ])
        await self._send_text_message(chat_id, message, keyboard)
    
    async def _show_help_section(self, chat_id: str, user: RubikaUser, section: str) -> None:
        """نمایش بخش‌های مختلف راهنما"""
        
        help_texts = {
            'help_connect': (
                '🔗 راهنمای اتصال حساب کاربری\n'
                '━━━━━━━━━━━━━━━━━━━━━━━\n\n'
                '📌 مرحله ۱: دریافت کد اتصال\n'
                'به پنل مدیریت سیستم HSC مراجعه کنید.\n'
                'از بخش "اتصال روبیکا" یک کد یکتا دریافت کنید.\n\n'
                '📌 مرحله ۲: ارسال کد به ربات\n'
                'کد دریافتی را به یکی از روش‌های زیر ارسال کنید:\n'
                '• روش ۱: روی دکمه "اتصال با کد" کلیک کنید\n'
                '• روش ۲: کد را مستقیماً تایپ کنید\n\n'
                '📌 مرحله ۳: تکمیل اتصال\n'
                'پس از ارسال کد، حساب شما به صورت خودکار متصل می‌شود.\n\n'
                '⚠️ نکات مهم:\n'
                '• هر کد فقط یک بار قابل استفاده است\n'
                '• کد تا ۶۰ دقیقه معتبر است\n'
                '• در صورت بروز مشکل، کد جدید دریافت کنید\n\n'
                '📱 روش جایگزین (پیامک):\n'
                'اگر کد ندارید، از "اتصال با پیامک" استفاده کنید.\n'
                'کد ملی ۱۰ رقمی و کد پرسنلی خود را وارد کنید.'
            ),
            
            'help_leave': (
                '🏖️ راهنمای درخواست مرخصی\n'
                '━━━━━━━━━━━━━━━━━━━━━━━\n\n'
                '📌 مرحله ۱: انتخاب نوع مرخصی\n'
                'از منوی اصلی روی "درخواست مرخصی" کلیک کنید.\n'
                'سپس نوع مرخصی را انتخاب کنید:\n'
                '• ☀️ مرخصی استحقاقی (روزانه)\n'
                '• ⏰ مرخصی ساعتی\n'
                '• 🏥 مرخصی استعلاجی (نیاز به مدرک پزشکی)\n'
                '• ⚠️ غیبت\n\n'
                '📌 مرحله ۲: وارد کردن تاریخ\n'
                'تاریخ مرخصی را به فرمت شمسی وارد کنید:\n'
                'مثال: ۱۴۰۳/۰۴/۱۵\n\n'
                '📌 مرحله ۳: انتخاب جایگزین\n'
                'کد پرسنلی فردی که جایگزین شما می‌شود را وارد کنید.\n'
                '⚠️ جایگزین باید در همان شیفت کاری شما باشد.\n\n'
                '📌 مرحله ۴: تأیید نهایی\n'
                'اطلاعات را بررسی و تأیید کنید.\n'
                'درخواست شما برای تأیید مدیر ارسال می‌شود.\n\n'
                '💡 نکته: برای مرخصی استعلاجی، عکس نامه پزشک ارسال کنید.'
            ),
            
            'help_voice': (
                '🎙️ راهنمای مرخصی صوتی\n'
                '━━━━━━━━━━━━━━━━━━━━━━━\n\n'
                'با ارسال پیام صوتی، درخواست مرخصی شما خودکار ثبت می‌شود!\n\n'
                '📌 نحوه استفاده:\n'
                '۱. روی "مرخصی صوتی" کلیک کنید\n'
                '۲. یک پیام صوتی ارسال کنید\n'
                '۳. منتظر پردازش باشید\n\n'
                '🎤 نمونه متن صوتی:\n'
                '"مرخصی استحقاقی میخوام، پنجشنبه ۱۵ تیر، جایگزین آقای رضایی کد ۱۲۳۴"\n\n'
                '📌 سیستم چه چیزی را تشخیص می‌دهد:\n'
                '• نوع مرخصی (استحقاقی/ساعتی/استعلاجی)\n'
                '• تاریخ درخواستی\n'
                '• ساعت شروع و پایان (برای مرخصی ساعتی)\n'
                '• کد پرسنلی جایگزین\n\n'
                '⚠️ نکات:\n'
                '• پیام صوتی را واضح و با صدای بلند ضبط کنید\n'
                '• فقط زبان فارسی پشتیبانی می‌شود\n'
                '• پس از پردازش، اطلاعات را تأیید کنید'
            ),
            
            'help_status': (
                '📊 راهنمای وضعیت درخواست‌ها\n'
                '━━━━━━━━━━━━━━━━━━━━━━━\n\n'
                'برای مشاهده وضعیت درخواست‌های مرخصی:\n'
                'از منوی اصلی روی "وضعیت درخواست‌ها" کلیک کنید.\n\n'
                '📌 نمادها:\n'
                '⏳ در انتظار تأیید جایگزین\n'
                '🔄 در انتظار تأیید مدیر\n'
                '✅ تأیید شده\n'
                '❌ رد شده\n\n'
                '📈 روند پیشرفت:\n'
                '• مرحله ۱: ثبت درخواست\n'
                '• مرحله ۲: تأیید جایگزین\n'
                '• مرحله ۳: تأیید مدیر\n\n'
                '💡 نکته: ۱۰ درخواست اخیر نمایش داده می‌شود.'
            ),
            
            'help_payslip': (
                '💰 راهنمای فیش حقوقی\n'
                '━━━━━━━━━━━━━━━━━━━━━━━\n\n'
                'برای مشاهده فیش حقوقی:\n'
                'از منوی اصلی روی "فیش حقوقی" کلیک کنید.\n\n'
                '📌 اطلاعات نمایش داده شده:\n'
                '• نام و نام خانوادگی\n'
                '• کد پرسنلی\n'
                '• سمت شغلی\n'
                '• مبلغ حقوق خالص\n'
                '• کسورات و مزایا\n\n'
                '⚠️ نکته: فیش حقوقی ماه جاری نمایش داده می‌شود.'
            ),
            
            'help_inbox': (
                '📋 راهنمای کارتابل مرخصی\n'
                '━━━━━━━━━━━━━━━━━━━━━━━\n\n'
                'کارتابل مرخصی برای مدیران و جایگزین‌هاست.\n\n'
                '📌 انواع درخواست‌ها:\n\n'
                '۱. 🔔 درخواست جایگزینی:\n'
                'کسی شما را به عنوان جایگزین معرفی کرده.\n'
                'باید تأیید یا رد کنید.\n\n'
                '۲. 🔔 درخواست تأیید مدیر:\n'
                'درخواست مرخصی کارمند منتظر تأیید شماست.\n'
                'اطلاعات را بررسی و تصمیم بگیرید.\n\n'
                '📌 عملیات:\n'
                '• ✅ تأیید: درخواست تأیید می‌شود\n'
                '• ❌ رد: دلیل رد را وارد کنید\n\n'
                '⚠️ نکته: درخواست‌های رد شده به اطلاع درخواست‌دهنده می‌رسد.'
            ),
            
            'help_faq': (
                '❓ سوالات متداول\n'
                '━━━━━━━━━━━━━━━━━━━━━━━\n\n'
                '۱. چگونه حساب خود را متصل کنم؟\n'
                'از بخش "اتصال حساب" استفاده کنید.\n\n'
                '۲. مرخصی چه زمانی تأیید می‌شود؟\n'
                'پس از تأیید جایگزین و مدیر.\n\n'
                '۳. آیا می‌توانم مرخصی رد شده را پیگیری کنم؟\n'
                'بله، در "وضعیت درخواست‌ها" دلیل رد نمایش داده می‌شود.\n\n'
                '۴. مرخصی استعلاجی چه تفاوتی دارد؟\n'
                'نیاز به ارسال عکس نامه پزشک دارد.\n\n'
                '۵. چگونه جایگزین انتخاب کنم؟\n'
                'کد پرسنلی فرد مورد نظر را وارد کنید.\n\n'
                '۶. آیا پیام صوتی ذخیره می‌شود؟\n'
                'خیر، فقط متن استخراج شده ذخیره می‌شود.\n\n'
                '۷. چگونه با پشتیبانی تماس بگیرم؟\n'
                'از بخش "تماس با ما" در پنل وب استفاده کنید.'
            ),
        }
        
        message = help_texts.get(section, 'بخش مورد نظر یافت نشد.')
        
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('help', '📚 بازگشت به راهنما')]),
            KeypadRow(buttons=[self._button('start', '🏠 منوی اصلی')]),
        ])
        await self._send_text_message(chat_id, message, keyboard)

    async def _handle_connect_button(self, chat_id: str, user: RubikaUser) -> None:
        message = (
            '🔗 اتصال به حساب کاربری\n\n'
            'برای اتصال، کد را از پنل وب دریافت کنید و دستور زیر را ارسال کنید:\n'
            '`/connect [کد]`\n\n'
            'مثال:\n'
            '`/connect abc123def456`'
        )
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
        ])
        await self._send_text_message(chat_id, message, keyboard)

    async def _send_account_status(self, chat_id: str, user: RubikaUser) -> None:
        """نمایش وضعیت حساب کاربری با جزئیات کامل"""
        display_name = self._display_name(user)
        is_operator = await self._is_gym_operator(user)
        
        if user.user:
            # دریافت اطلاعات پروفایل کاربر
            @_sync_db
            def get_profile_info():
                from accounts.models import UserProfile
                try:
                    profile = UserProfile.objects.select_related('position', 'section').get(user=user.user)
                    
                    # نام کامل
                    full_name = user.user.get_full_name()
                    if not full_name:
                        full_name = user.user.username
                    
                    # کد پرسنلی
                    personnel_code = profile.personnel_code or 'نامشخص'
                    
                    # سمت
                    position = profile.position.name if profile.position else 'نامشخص'
                    
                    # بخش
                    section = profile.section.name if profile.section else 'نامشخص'
                    
                    # عکس پروفایل
                    image_path = None
                    if profile.image:
                        try:
                            image_path = profile.image.path
                        except Exception:
                            image_path = None
                    
                    return {
                        'full_name': full_name,
                        'personnel_code': personnel_code,
                        'position': position,
                        'section': section,
                        'image_path': image_path,
                        'username': user.user.username
                    }
                except UserProfile.DoesNotExist:
                    return {
                        'full_name': user.user.get_full_name() or user.user.username,
                        'personnel_code': 'نامشخص',
                        'position': 'نامشخص',
                        'section': 'نامشخص',
                        'image_path': None,
                        'username': user.user.username
                    }
            
            profile_info = await get_profile_info()
            
            # ساخت پیام
            message_lines = [
                '👤 اطلاعات حساب کاربری',
                '',
                f'✅ وضعیت: متصل',
                f'👤 نام: {profile_info["full_name"]} ({profile_info["personnel_code"]})',
                f'💼 سمت: {profile_info["position"]}',
                f'🏢 بخش: {profile_info["section"]}',
                f'🆔 نام کاربری: {profile_info["username"]}',
            ]
            
            message = '\n'.join(message_lines)
            
            # ارسال عکس پروفایل اگر موجود باشد
            if profile_info['image_path']:
                try:
                    # ارسال عکس با کپشن
                    def send_profile_image():
                        from rubika_bot.services import RubPyIntegrationService
                        service = RubPyIntegrationService.get_instance()
                        return service._run_sync(
                            service.client.send_file(
                                chat_id=chat_id,
                                file=profile_info['image_path'],
                                text=message,
                                type='Image'
                            )
                        )
                    
                    await _sync_db(send_profile_image)()
                    
                    # ارسال دکمه‌ها به صورت جداگانه
                    buttons = self._build_command_keyboard(connected=True, operator=is_operator)
                    await self._send_text_message(chat_id, '👇 از منوی زیر استفاده کنید:', buttons)
                    
                    logger.info(f"Sent profile image to {chat_id}")
                except Exception as e:
                    logger.error(f"Error sending profile image: {e}", exc_info=True)
                    # اگر ارسال عکس با خطا مواجه شد، فقط متن را ارسال کن
                    buttons = self._build_command_keyboard(connected=True, operator=is_operator)
                    await self._send_text_message(chat_id, message, buttons)
            else:
                # اگر عکس نداشت، فقط متن را با دکمه‌ها ارسال کن
                buttons = self._build_command_keyboard(connected=True, operator=is_operator)
                await self._send_text_message(chat_id, message, buttons)
        else:
            message = f'📊 وضعیت حساب:\n\n❌ متصل نشده\n👤 نام: {display_name}\n\n💡 برای اتصال از دکمه‌های زیر استفاده کنید:'
            buttons = self._build_command_keyboard(connected=False)
            await self._send_text_message(chat_id, message, buttons)

    async def _disconnect_user(self, chat_id: str, user: RubikaUser) -> None:
        @_sync_db
        def disconnect_link():
            linked_user = user.user
            if not linked_user:
                return None
            username = linked_user.username
            user.user = None
            user.save(update_fields=['user'])
            return username

        username = await disconnect_link()
        if username:
            message = f'✅ حساب کاربری "{username}" با موفقیت قطع شد.\n\n💡 برای اتصال مجدد می‌توانید از دکمه‌های زیر استفاده کنید:'
        else:
            message = '⚠️ شما به هیچ حساب کاربری متصل نیستید.'
        
        buttons = self._build_command_keyboard(connected=False)
        await self._send_text_message(chat_id, message, buttons)

    async def _show_security_regs(self, chat_id: str, user: RubikaUser) -> None:
        from rubika_bot.security_regulations_handler import show_security_regs_hub
        await show_security_regs_hub(self, chat_id, user, _sync_db)

    async def _show_my_dependents(self, chat_id: str, user: RubikaUser) -> None:
        """نمایش خلاصه افراد تحت تکفل پرسنل و لینک پورتال وب برای ویرایش/تکمیل."""
        if not user.user:
            await self._send_text_message(
                chat_id,
                '⚠️ برای مشاهده و تکمیل اطلاعات افراد تحت تکفل، ابتدا باید حساب کاربری خود را متصل کنید.',
                self._build_command_keyboard(connected=False),
            )
            return

        @_sync_db
        def get_dependents_summary():
            from accounts.models import DependentChangeRequest, UserProfile
            try:
                profile = UserProfile.objects.prefetch_related('dependents').get(user=user.user)
                dependents = list(profile.dependents.all().order_by('last_name', 'first_name'))
                pending_count = DependentChangeRequest.objects.filter(
                    personnel=profile, status=DependentChangeRequest.Status.PENDING
                ).count()
                return {
                    'profile': profile,
                    'dependents': dependents,
                    'pending_count': pending_count,
                    'address': profile.address or 'ثبت نشده',
                }
            except UserProfile.DoesNotExist:
                return None

        summary = await get_dependents_summary()
        if not summary:
            await self._send_text_message(
                chat_id,
                '❌ پرونده پرسنلی شما در سامانه یافت نشد.',
                self._build_command_keyboard(connected=True),
            )
            return

        dependents = summary['dependents']
        pending_count = summary['pending_count']
        full_name = user.user.get_full_name() or user.user.username

        lines = [
            f'👨‍👩‍👧 افراد تحت تکفل — {full_name}',
            '━━━━━━━━━━━━━━━━━━━━━━━',
            f'🏠 آدرس ثبت‌شده شما: {summary["address"]}',
            f'👥 تعداد افراد تحت تکفل: {len(dependents)} نفر',
        ]

        if dependents:
            lines.append('\n📋 لیست افراد ثبت‌شده:')
            for i, dep in enumerate(dependents, 1):
                rel = dep.get_relationship_display() if hasattr(dep, 'get_relationship_display') else dep.relationship
                status_part = f' ({dep.disease_type})' if dep.disease_type else ''
                lines.append(f'  {i}. {dep.first_name} {dep.last_name} — نسبت: {rel}{status_part}')
        else:
            lines.append('\nℹ️ در حال حاضر فرد تحت تکفلی برای شما ثبت نشده است.')

        if pending_count > 0:
            lines.append(f'\n⏳ شما {pending_count} درخواست در انتظار بررسی توسط منابع انسانی دارید.')

        lines.extend([
            '',
            '📝 جهت تکمیل اطلاعات، ویرایش یا افزودن فرد جدید به سامانه مراجعه فرمایید:',
            '🔗 https://miepcoj.ir/d/',
            '',
            '📱 ورود با کد پرسنلی و رمز یکبارمصرف پیامکی'
        ])

        keyboard = Keypad(rows=[
            KeypadRow(buttons=[
                self._button('start', '🏠 منوی اصلی'),
            ])
        ])
        await self._send_text_message(chat_id, '\n'.join(lines), keyboard)

    async def _handle_payslip_request(self, chat_id: str, user: RubikaUser) -> None:
        """نمایش لیست فیش‌های حقوقی موجود برای کاربر"""
        # Import در ابتدای تابع
        from rubpy.bot.models import Keypad, KeypadRow
        
        if not user.user:
            message = '⚠️ برای دریافت فیش حقوقی، ابتدا باید به حساب کاربری خود متصل شوید.\n\n🔗 از دکمه‌های زیر برای اتصال استفاده کنید:'
            buttons = self._build_command_keyboard(connected=False)
            await self._send_text_message(chat_id, message, buttons)
            return
        
        # Get user profile and payslips (optimized with select_related)
        @_sync_db
        def get_payslips():
            from accounts.models import UserProfile, Payslip
            try:
                profile = UserProfile.objects.select_related('position', 'section').get(user=user.user)
                payslips = list(Payslip.objects.filter(user_profile=profile).order_by('-year', '-month')[:12])
                return profile, payslips
            except UserProfile.DoesNotExist:
                return None, []
        
        profile, payslips = await get_payslips()
        
        if not profile:
            message = '⚠️ پروفایل کاربری شما یافت نشد.\n\nلطفاً با پشتیبانی تماس بگیرید.'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
            return
        
        if not payslips:
            message = '📭 هیچ فیش حقوقی برای شما ثبت نشده است.'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
            return
        
        # Build keyboard with available payslips
        message_lines = [
            '💰 فیش‌های حقوقی موجود:',
            '',
            '👇 یکی از ماه‌های زیر را انتخاب کنید:'
        ]
        
        # Create buttons for each payslip (max 2 per row)
        rows = []
        current_row = []
        
        # Persian month names
        persian_months = {
            1: 'فروردین', 2: 'اردیبهشت', 3: 'خرداد', 4: 'تیر',
            5: 'مرداد', 6: 'شهریور', 7: 'مهر', 8: 'آبان',
            9: 'آذر', 10: 'دی', 11: 'بهمن', 12: 'اسفند'
        }
        
        for payslip in payslips:
            month_name = persian_months.get(payslip.month, str(payslip.month))
            button_id = f'payslip_{payslip.year}_{payslip.month}'
            button_label = f'{month_name} {payslip.year}'
            
            current_row.append((button_id, button_label))
            
            if len(current_row) == 2:
                rows.append(current_row)
                current_row = []
        
        # Add remaining button if any
        if current_row:
            rows.append(current_row)
        
        # Add back button
        rows.append([('start', '🏠 بازگشت به منوی اصلی')])
        
        keypad_rows = [KeypadRow(buttons=[self._button(button_id, label) for button_id, label in row]) for row in rows]
        keyboard = Keypad(rows=keypad_rows)
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)

    async def _send_payslip_file(self, chat_id: str, user: RubikaUser, button_id: str) -> None:
        """ارسال فایل فیش حقوقی به کاربر"""
        if not user.user:
            message = '⚠️ برای دریافت فیش حقوقی، ابتدا باید به حساب کاربری خود متصل شوید.'
            await self._send_text_message(chat_id, message)
            return
        
        # Parse button_id to extract year and month (format: payslip_YYYY_MM)
        try:
            parts = button_id.split('_')
            # تبدیل اعداد فارسی و عربی به انگلیسی
            year = int(normalize_digits(parts[1]))
            month = int(normalize_digits(parts[2]))
        except (IndexError, ValueError):
            message = '❌ خطا در شناسایی فیش حقوقی.'
            await self._send_text_message(chat_id, message)
            return
        
        # Get payslip from database (optimized with select_related)
        @_sync_db
        def get_payslip():
            from accounts.models import UserProfile, Payslip
            try:
                profile = UserProfile.objects.select_related('position', 'section').get(user=user.user)
                payslip = Payslip.objects.select_related('user_profile').get(user_profile=profile, year=year, month=month)
                return payslip
            except (UserProfile.DoesNotExist, Payslip.DoesNotExist):
                return None
        
        payslip = await get_payslip()
        
        if not payslip:
            message = '❌ فیش حقوقی مورد نظر یافت نشد.'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('payslip', '🔙 بازگشت به لیست'), self._button('start', '🏠 منوی اصلی')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
            return
        
        if not payslip.file:
            message = '❌ فایل فیش حقوقی موجود نیست.'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('payslip', '🔙 بازگشت به لیست'), self._button('start', '🏠 منوی اصلی')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
            return
        
        # Send file to user
        try:
            # Get file path
            @_sync_db
            def get_file_path():
                try:
                    return payslip.file.path
                except Exception as e:
                    logger.error(f"Error getting payslip file path: {e}")
                    return None
            
            file_path = await get_file_path()
            
            if not file_path:
                message = '❌ خطا در دسترسی به فایل فیش حقوقی.'
                keyboard = Keypad(rows=[
                    KeypadRow(buttons=[self._button('payslip', '🔙 بازگشت به لیست'), self._button('start', '🏠 منوی اصلی')])
                ])
                await self._send_text_message(chat_id, message, keyboard)
                return
            
            # Persian month names for caption
            persian_months = {
                1: 'فروردین', 2: 'اردیبهشت', 3: 'خرداد', 4: 'تیر',
                5: 'مرداد', 6: 'شهریور', 7: 'مهر', 8: 'آبان',
                9: 'آذر', 10: 'دی', 11: 'بهمن', 12: 'اسفند'
            }
            month_name = persian_months.get(month, str(month))
            
            # Send confirmation message first
            await self._send_text_message(chat_id, f'📄 در حال ارسال فیش حقوقی {month_name} {year}...')
            
            # Get file extension and create display filename
            import os
            file_ext = os.path.splitext(payslip.file.name)[1] or '.pdf'
            filename = f'payslip_{year}_{month:02d}{file_ext}'
            
            # Send file using async method
            try:
                # Use engine's async _send_file method which properly handles the async call
                await self._send_file(
                    chat_id=chat_id,
                    file_path=file_path,
                    file_name=filename,
                    text=f'💰 فیش حقوقی {month_name} {year}',
                    file_type='File'
                )
                logger.info(f"Sent payslip file to {chat_id}: {year}/{month}")
                
                # ارسال پیام با دکمه‌های بازگشت
                success_message = '✅ فیش حقوقی با موفقیت ارسال شد.'
                keyboard = Keypad(rows=[
                    KeypadRow(buttons=[self._button('payslip', '📋 فیش‌های دیگر'), self._button('start', '🏠 منوی اصلی')])
                ])
                await self._send_text_message(chat_id, success_message, keyboard)
            except Exception as e:
                logger.error(f"Error sending payslip file via rubpy: {e}", exc_info=True)
                message = '❌ خطا در ارسال فایل. لطفاً از طریق پنل وب اقدام کنید.'
                keyboard = Keypad(rows=[
                    KeypadRow(buttons=[self._button('payslip', '🔙 بازگشت به لیست'), self._button('start', '🏠 منوی اصلی')])
                ])
                await self._send_text_message(chat_id, message, keyboard)
                
        except Exception as exc:
            logger.exception(f"Error in _send_payslip_file: {exc}")
            message = '❌ خطا در ارسال فیش حقوقی. لطفاً دوباره تلاش کنید.'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('payslip', '🔙 بازگشت به لیست'), self._button('start', '🏠 منوی اصلی')])
            ])
            await self._send_text_message(chat_id, message, keyboard)

    async def _process_connection_code(self, chat_id: str, user: RubikaUser, args: Sequence[str]) -> None:
        if not args:
            await self._handle_connect_button(chat_id, user)
            return
        # تبدیل اعداد فارسی و عربی به انگلیسی در کد اتصال
        code_value = normalize_digits(args[0])
        
        @_sync_db
        def get_code():
            return RubikaConnectionCode.objects.filter(code=code_value, used=False, expires_at__gt=timezone.now()).select_related('user').first()
        
        code = await get_code()

        if not code:
            message = '❌ کد اتصال نامعتبر، استفاده شده یا منقضی شده است.\n\n💡 لطفاً کد جدیدی از پنل وب دریافت کنید.'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('connect', '🔗 راهنمای اتصال'), self._button('start', '🏠 منوی اصلی')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
            return

        previous_username = user.user.username if user.user and user.user != code.user else None

        @_sync_db
        def link_user():
            from django.db import transaction
            with transaction.atomic():
                existing = RubikaUser.objects.filter(user=code.user).exclude(pk=user.pk).first()
                if existing:
                    existing.user = None
                    existing.save(update_fields=['user'])
                user.user = code.user
                user.save(update_fields=['user'])

        try:
            await link_user()
        except Exception as exc:
            logger.exception("Failed to link user %s to code user %s", user, code.user)
            buttons = Keypad(rows=[
                KeypadRow(buttons=[self._button('connect', '🔗 راهنمای اتصال'), self._button('start', '🏠 منوی اصلی')])
            ])
            await self._send_text_message(chat_id, '❌ خطا در اتصال حساب. لطفاً دوباره تلاش کنید.', buttons)
            return

        await _sync_db(code.mark_used)(chat_id=chat_id)

        if previous_username:
            welcome = f'✅ حساب شما از "{previous_username}" به "{code.user.username}" تغییر یافت!\n\n💡 می‌توانید از امکانات ربات استفاده کنید:'
        else:
            welcome = f'✅ حساب شما با موفقیت به "{code.user.username}" متصل شد!\n\n💡 می‌توانید از امکانات ربات استفاده کنید:'
        
        buttons = self._build_command_keyboard(connected=True, operator=await self._is_gym_operator(user))
        await self._send_text_message(chat_id, welcome, buttons)

    async def _send_text_message(self, chat_id: str, text: str, inline_keyboard: Optional[Keypad] = None) -> None:
        try:
            await self.client.send_message(chat_id=chat_id, text=text, inline_keypad=inline_keyboard)
            await _sync_db(WebhookLog.log_outgoing)('پیام ارسالی', f'پیام به {chat_id} ارسال شد', {'text': text[:120]})
        except Exception as exc:
            logger.exception("Failed to send message to chat %s", chat_id)
            await _sync_db(WebhookLog.log_error)('ارسال پیام ناموفق', str(exc), {'chat_id': chat_id})

    async def _send_file(self, chat_id: str, file_path: str, file_name: str, text: str = '', file_type: str = 'File') -> None:
        """
        ارسال فایل به کاربر به صورت async
        این متد مشابه _send_text_message مستقیماً از await استفاده می‌کند
        """
        try:
            await self.client.send_file(
                chat_id=chat_id,
                file=file_path,
                file_name=file_name,
                text=text,
                type=file_type
            )
            await _sync_db(WebhookLog.log_outgoing)(
                'ارسال فایل', 
                f'فایل به {chat_id} ارسال شد', 
                {'file_name': file_name, 'file_type': file_type}
            )
        except Exception as exc:
            logger.exception("Failed to send file to chat %s", chat_id)
            await _sync_db(WebhookLog.log_error)(
                'ارسال فایل ناموفق', 
                str(exc), 
                {'chat_id': chat_id, 'file_name': file_name}
            )
            raise

    # ============= Leave Request Handlers =============
    
    async def _start_leave_request(self, chat_id: str, user: RubikaUser) -> None:
        """شروع فرایند درخواست مرخصی"""
        if not user.user:
            message = '⚠️ برای ثبت درخواست مرخصی، ابتدا باید به حساب کاربری خود متصل شوید.\n\n🔗 از دکمه‌های زیر برای اتصال استفاده کنید:'
            buttons = self._build_command_keyboard(connected=False)
            await self._send_text_message(chat_id, message, buttons)
            return
        
        # Create or get leave request state
        @_sync_db
        def init_leave_state():
            from rubika_bot.models import LeaveRequestState
            state, created = LeaveRequestState.objects.get_or_create(rubika_user=user)
            state.reset()
            state.update_step('leave_type')
            return state
        
        await init_leave_state()
        
        # Send leave type selection
        message_lines = [
            '🏖️ درخواست مرخصی جدید',
            '',
            'لطفاً نوع مرخصی خود را انتخاب کنید:',
        ]
        
        # Build leave type keyboard
        leave_types = [
            ('leavetype_regular', '📅 مرخصی استحقاقی'),
            ('leavetype_absence', '❌ غیبت'),
            ('leavetype_hourly', '⏰ مرخصی ساعتی'),
            ('leavetype_sick_leave', '🏥 مرخصی استعلاجی'),
        ]
        
        rows = [
            [leave_types[0], leave_types[1]],
            [leave_types[2], leave_types[3]],
            [('cancel_leave', '❌ انصراف')]
        ]
        
        keypad_rows = [KeypadRow(buttons=[self._button(bid, label) for bid, label in row]) for row in rows]
        keyboard = Keypad(rows=keypad_rows)
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _start_voice_leave(self, chat_id: str, user: RubikaUser) -> None:
        """شروع فرایند درخواست مرخصی صوتی"""
        if not user.user:
            message = '⚠️ برای ثبت درخواست مرخصی، ابتدا باید به حساب کاربری خود متصل شوید.\n\n🔗 از دکمه‌های زیر برای اتصال استفاده کنید:'
            buttons = self._build_command_keyboard(connected=False)
            await self._send_text_message(chat_id, message, buttons)
            return

        @_sync_db
        def init_voice_state():
            from rubika_bot.models import LeaveRequestState
            state, created = LeaveRequestState.objects.get_or_create(rubika_user=user)
            state.reset()
            state.update_step('voice_pending')
            return state

        await init_voice_state()

        message_lines = [
            '🎙️ درخواست مرخصی صوتی',
            '',
            'لطفاً پیام صوتی خود را ارسال کنید.',
            '',
            'در پیام صوتی خود بگویید:',
            '• نوع مرخصی (استحقاقی/غیبت/ساعتی/استعلاجی)',
            '• تاریخ مرخصی (مثلاً ۲۵ تیر)',
            '• نوع شیفت (روزکار/عصرکار/شبکار)',
            '• ساعت شروع و پایان (برای مرخصی ساعتی)',
            '• توضیحات (اختیاری)',
            '',
            '💡 مثال:',
            '«مرخصی استحقاقی برای فردا روزکار اول»',
            '',
            '❌ برای انصراف دکمه زیر را فشار دهید:',
        ]

        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
        ])

        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)

    async def _handle_voice_leave_confirm(self, chat_id: str, user: RubikaUser) -> None:
        """تایید نهایی درخواست مرخصی صوتی - ابتدا جایگزین را می‌پرسد"""
        # چک کن آیا مرخصی regular هست (نیاز به جایگزین دارد)
        @_sync_db
        def get_leave_type():
            from rubika_bot.models import LeaveRequestState
            try:
                state = LeaveRequestState.objects.get(rubika_user=user)
                return state.data.get('leave_type', 'regular')
            except LeaveRequestState.DoesNotExist:
                return 'regular'

        leave_type = await get_leave_type()

        if leave_type == 'regular':
            # مرخصی استحقاقی → نیاز به انتخاب جایگزین
            # آپدیت state به مرحله انتخاب جایگزین
            @_sync_db
            def update_state_for_replacement():
                from rubika_bot.models import LeaveRequestState
                state = LeaveRequestState.objects.get(rubika_user=user)
                state.update_step('voice_replacement_code')

            await update_state_for_replacement()

            # دریافت اطلاعات سمت کاربر
            @_sync_db
            def get_user_position():
                from accounts.models import UserProfile
                try:
                    profile = UserProfile.objects.select_related('position').get(user=user.user)
                    if profile.position:
                        return profile.position.name
                    return None
                except UserProfile.DoesNotExist:
                    return None

            position_name = await get_user_position()

            message_lines = [
                '👤 انتخاب جایگزین',
                '',
            ]
            if position_name:
                message_lines.append(f'📌 سمت شما: {position_name}')
                message_lines.append('')
            message_lines.append('🔍 لطفاً کد پرسنلی جایگزین خود را وارد کنید:')
            message_lines.extend([
                '',
                'مثال: 12345',
                '',
                '💡 یا از دکمه زیر برای انصراف استفاده کنید:',
            ])

            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
            ])

            await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
        elif leave_type == 'sick_leave':
            @_sync_db
            def mark_voice_for_medical():
                from rubika_bot.models import LeaveRequestState
                state = LeaveRequestState.objects.get(rubika_user=user)
                state.data['from_voice'] = True
                state.save()

            await mark_voice_for_medical()
            await self._ask_for_medical_document(chat_id, user)
        else:
            # مرخصی ساعتی/غیبت → بدون جایگزین ثبت می‌شود
            await self._save_voice_leave_request(chat_id, user)

    async def _save_voice_leave_request(self, chat_id: str, user: RubikaUser, replacement_id=None) -> None:
        """ذخیره درخواست مرخصی صوتی"""
        @_sync_db
        def get_state_and_save():
            from rubika_bot.models import LeaveRequestState
            from leave_reports.models import ShiftReport
            from accounts.models import UserProfile
            from datetime import datetime, timedelta
            from django.utils import timezone
            import jdatetime

            try:
                state = LeaveRequestState.objects.select_related(
                    'rubika_user', 'rubika_user__user'
                ).get(rubika_user=user)
            except LeaveRequestState.DoesNotExist:
                return False, 'وضعیت درخواست یافت نشد.'

            data = state.data

            try:
                if data.get('leave_type') == 'sick_leave':
                    import os
                    med_rel_path = data.get('medical_document_path')
                    med_abs_path = os.path.join(settings.MEDIA_ROOT, med_rel_path) if med_rel_path else None
                    if not med_rel_path or not med_abs_path or not os.path.exists(med_abs_path):
                        return False, 'برای مرخصی استعلاجی، ارسال عکس برگ استعلاجی الزامی است.'

                shift_date = datetime.fromisoformat(data['date']).date()

                from leave_reports.registration_window import validate_submission_date
                submission_error = validate_submission_date(shift_date)
                if submission_error:
                    return False, f'⚠️ {submission_error}'

                profile = UserProfile.objects.select_related(
                    'position', 'section', 'user'
                ).get(user=user.user)

                leave_request = ShiftReport()
                leave_request.user = user.user
                leave_request.leave_type = data['leave_type']
                leave_request.shift_date = shift_date
                leave_request.shift_type = data.get('shift_type', 'day')
                leave_request.work_group = profile.group or 'نامشخص'
                leave_request.crate_by = profile

                if data.get('description'):
                    leave_request.description = data['description']

                if data.get('start_time'):
                    from datetime import time as dt_time
                    leave_request.start_time = dt_time.fromisoformat(data['start_time'])
                if data.get('end_time'):
                    from datetime import time as dt_time
                    leave_request.end_time = dt_time.fromisoformat(data['end_time'])
                if data.get('leave_hours'):
                    leave_request.leave_hours = data['leave_hours']

                if leave_request.leave_type in ['absence', 'sick_leave', 'hourly']:
                    leave_request.status = 'pending_approval'
                    leave_request.replacement_approved = True
                else:
                    leave_request.status = 'pending_replacement'
                    # اگر جایگزین مشخص شده باشد
                    if replacement_id:
                        from django.contrib.auth.models import User as DjangoUser
                        try:
                            replacement_user = DjangoUser.objects.get(id=replacement_id)
                            leave_request.replacement_person = replacement_user
                            leave_request.replacement_approved = False
                        except DjangoUser.DoesNotExist:
                            pass

                leave_request.save()
                state.reset()
                return True, leave_request.id

            except Exception as e:
                logger.exception(f"Error saving voice leave request: {e}")
                return False, str(e)

        success, result = await get_state_and_save()

        if success:
            message = f'✅ درخواست مرخصی شما با موفقیت ثبت شد!\n\n🎫 شماره درخواست: {result}\n\n📱 وضعیت درخواست را از پنل وب سایت پیگیری کنید.'
        else:
            message = f'❌ خطا در ثبت درخواست:\n{result}\n\nلطفاً دوباره تلاش کنید.'

        buttons = self._build_command_keyboard(connected=True)
        await self._send_text_message(chat_id, message, buttons)

    async def _cancel_leave_request(self, chat_id: str, user: RubikaUser) -> None:
        """لغو فرایند درخواست مرخصی"""
        @_sync_db
        def reset_state():
            from rubika_bot.models import LeaveRequestState
            try:
                state = LeaveRequestState.objects.get(rubika_user=user)
                state.reset()
            except LeaveRequestState.DoesNotExist:
                pass
        
        await reset_state()
        message = '❌ فرایند درخواست مرخصی لغو شد.'
        buttons = self._build_command_keyboard(connected=True)
        await self._send_text_message(chat_id, message, buttons)
    
    async def _cancel_rejection(self, chat_id: str, user: RubikaUser) -> None:
        """لغو فرایند رد درخواست"""
        @_sync_db
        def reset_state():
            from rubika_bot.models import LeaveRequestState
            try:
                state = LeaveRequestState.objects.get(rubika_user=user)
                state.reset()
            except LeaveRequestState.DoesNotExist:
                pass
        
        await reset_state()
        message = '❌ فرایند رد درخواست لغو شد.'
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
        ])
        await self._send_text_message(chat_id, message, keyboard)

    async def _show_leave_inbox(self, chat_id: str, user: RubikaUser) -> None:
        """نمایش کارتابل مرخصی - لیست درخواست‌های منتظر تایید"""
        if not user.user:
            message = '⚠️ برای مشاهده کارتابل مرخصی، ابتدا باید به حساب کاربری خود متصل شوید.'
            buttons = self._build_command_keyboard(connected=False)
            await self._send_text_message(chat_id, message, buttons)
            return
        
        # دریافت لیست درخواست‌های منتظر تایید
        @_sync_db
        def get_pending_leaves():
            from leave_reports.models import ShiftReport
            import jdatetime
            
            pending_leaves = []
            
            # 1. درخواست‌هایی که من جایگزین آن‌ها هستم
            pending_as_replacement = list(ShiftReport.objects.filter(
                replacement_person=user.user,
                status='pending_replacement',
                replacement_approved=False
            ).select_related('user', 'user__userprofile').order_by('-created_at')[:10])
            
            for leave in pending_as_replacement:
                # پیدا کردن تأییدکننده مرخصی
                approver = leave.get_required_approver()
                approver_info = None
                if approver and approver.user:
                    approver_name = approver.user.get_full_name() or approver.user.username
                    approver_code = approver.personnel_code if approver.personnel_code else None
                    approver_info = approver_name
                    if approver_code:
                        approver_info += f' (کد: {approver_code})'
                
                pending_leaves.append({
                    'id': leave.id,
                    'type': 'replacement',
                    'requester': leave.user.get_full_name() or leave.user.username,
                    'requester_code': getattr(leave.user.userprofile, 'personnel_code', None) if hasattr(leave.user, 'userprofile') else None,
                    'leave_type': leave.get_leave_type_display(),
                    'date': jdatetime.date.fromgregorian(date=leave.shift_date).strftime('%Y/%m/%d'),
                    'shift': leave.get_shift_type_display(),
                    'approver': approver_info,
                })
            
            # 2. درخواست‌هایی که باید به عنوان مدیر تأیید کنم
            user_profile = getattr(user.user, 'userprofile', None)
            if user_profile:
                all_pending = ShiftReport.objects.filter(
                    status='pending_approval',
                    replacement_approved=True
                ).select_related('user', 'user__userprofile', 'replacement_person').order_by('-created_at')[:20]
                
                for leave in all_pending:
                    approver = leave.get_required_approver()
                    if approver and approver == user_profile:
                        # اطلاعات تأییدکننده (که خود کاربر است)
                        approver_info = None
                        if approver and approver.user:
                            approver_name = approver.user.get_full_name() or approver.user.username
                            approver_code = approver.personnel_code if approver.personnel_code else None
                            approver_info = approver_name
                            if approver_code:
                                approver_info += f' (کد: {approver_code})'
                        
                        pending_leaves.append({
                            'id': leave.id,
                            'type': 'manager',
                            'requester': leave.user.get_full_name() or leave.user.username,
                            'requester_code': getattr(leave.user.userprofile, 'personnel_code', None) if hasattr(leave.user, 'userprofile') else None,
                            'leave_type': leave.get_leave_type_display(),
                            'date': jdatetime.date.fromgregorian(date=leave.shift_date).strftime('%Y/%m/%d'),
                            'shift': leave.get_shift_type_display(),
                            'replacement': leave.replacement_person.get_full_name() if leave.replacement_person else None,
                            'approver': approver_info,
                        })
            
            return pending_leaves
        
        pending_leaves = await get_pending_leaves()
        
        if not pending_leaves:
            message = '📭 شما هیچ درخواست مرخصی منتظر تایید ندارید.'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
            return
        
        # ارسال هر درخواست به صورت جداگانه با دکمه‌های تایید/رد
        message_header = f'📋 کارتابل مرخصی\n\n✅ شما {len(pending_leaves)} درخواست منتظر تایید دارید:\n'
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
        ])
        await self._send_text_message(chat_id, message_header, keyboard)
        
        # ارسال هر درخواست با دکمه‌های تایید/رد
        for leave in pending_leaves:
            # ساخت متن درخواست
            message_lines = []
            
            if leave['type'] == 'replacement':
                message_lines.append('🔔 درخواست جایگزینی')
            else:
                message_lines.append('🔔 درخواست تایید مدیر')
            
            message_lines.append('')
            
            # اطلاعات درخواست‌دهنده
            requester_info = f'👤 {leave["requester"]}'
            if leave['requester_code']:
                requester_info += f' (کد: {leave["requester_code"]})'
            message_lines.append(requester_info)
            
            message_lines.extend([
                f'📌 نوع: {leave["leave_type"]}',
                f'📅 تاریخ: {leave["date"]}',
                f'🕐 شیفت: {leave["shift"]}',
            ])
            
            # نمایش تأییدکننده مرخصی
            if leave.get('approver'):
                message_lines.append(f'✅ تأییدکننده: {leave["approver"]}')
            
            # اگر مدیر است و جایگزین دارد
            if leave['type'] == 'manager' and leave.get('replacement'):
                message_lines.append(f'👥 جایگزین: {leave["replacement"]}')
            
            message_lines.extend([
                '',
                '❓ لطفاً تصمیم خود را اعلام کنید:',
            ])
            
            message = '\n'.join(message_lines)
            
            # ساخت دکمه‌های تایید و رد
            approve_button_id = f'approve_leave_{leave["type"]}_{leave["id"]}'
            reject_button_id = f'reject_leave_{leave["type"]}_{leave["id"]}'
            
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[
                    self._button(approve_button_id, '✅ تایید'),
                    self._button(reject_button_id, '❌ رد')
                ])
            ])
            
            await self._send_text_message(chat_id, message, keyboard)
            
            # تاخیر کوچک بین ارسال پیام‌ها (برای جلوگیری از rate limiting)
            import asyncio
            await asyncio.sleep(0.5)
    
    async def _show_my_leaves(self, chat_id: str, user: RubikaUser) -> None:
        """نمایش وضعیت درخواست‌های مرخصی خود کاربر"""
        if not user.user:
            message = '⚠️ برای مشاهده درخواست‌ها، ابتدا باید به حساب کاربری خود متصل شوید.'
            buttons = self._build_command_keyboard(connected=False)
            await self._send_text_message(chat_id, message, buttons)
            return
        
        @_sync_db
        def get_my_leaves():
            from leave_reports.models import ShiftReport
            import jdatetime
            
            leaves = ShiftReport.objects.filter(
                user=user.user
            ).select_related('replacement_person', 'final_approver', 'rejected_by').order_by('-created_at')[:10]
            
            result = []
            for leave in leaves:
                # تبدیل تاریخ به شمسی
                import jdatetime
                jalali_date = jdatetime.date.fromgregorian(date=leave.shift_date).strftime('%Y/%m/%d')
                
                # محاسبه روند
                progress = self._get_leave_progress(leave)
                result.append({
                    'id': leave.id,
                    'leave_type': leave.get_leave_type_display(),
                    'date': jalali_date,
                    'shift': leave.get_shift_type_display(),
                    'status': leave.get_status_display(),
                    'status_code': leave.status,
                    'progress': progress,
                    'replacement': leave.replacement_person.get_full_name() if leave.replacement_person else None,
                    'replacement_approved': leave.replacement_approved,
                    'approver': leave.final_approver.user.get_full_name() if leave.final_approver and leave.final_approver.user else None,
                    'final_approved_at': leave.final_approved_at,
                    'rejection_reason': leave.rejection_reason,
                    'rejected_by': leave.rejected_by.get_full_name() if leave.rejected_by else None,
                })
            return result
        
        leaves = await get_my_leaves()
        
        if not leaves:
            message = '📭 شما هیچ درخواست مرخصی ثبت شده ندارید.'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
            return
        
        # Header
        message_header = f'📊 وضعیت درخواست‌های مرخصی\n\n📋 {len(leaves)} درخواست اخیر:\n'
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
        ])
        await self._send_text_message(chat_id, message_header, keyboard)
        
        # نمایش هر درخواست
        for leave in leaves:
            message_lines = []
            
            # عنوان با آیکون وضعیت
            status_icons = {
                'pending_replacement': '⏳',
                'pending_approval': '🔄',
                'approved': '✅',
                'rejected': '❌',
            }
            icon = status_icons.get(leave['status_code'], '❓')
            message_lines.append(f'{icon} {leave["leave_type"]}')
            message_lines.append('')
            
            # اطلاعات درخواست
            message_lines.extend([
                f'📅 تاریخ: {leave["date"]}',
                f'🕐 شیفت: {leave["shift"]}',
                f'📌 وضعیت: {leave["status"]}',
            ])
            
            # نمایش روند پیشرفت
            message_lines.append('')
            message_lines.append('📈 روند:')
            message_lines.append(leave['progress'])
            
            # اطلاعات تکمیلی
            if leave['replacement']:
                rep_status = '✅' if leave['replacement_approved'] else '⏳'
                message_lines.append(f'{rep_status} جایگزین: {leave["replacement"]}')
            
            if leave['approver']:
                message_lines.append(f'👤 تأییدکننده: {leave["approver"]}')
            
            if leave['final_approved_at']:
                message_lines.append(f'✅ تاریخ تأیید: {leave["final_approved_at"]}')
            
            if leave['status_code'] == 'rejected':
                if leave['rejection_reason']:
                    message_lines.append(f'❌ دلیل رد: {leave["rejection_reason"]}')
                if leave['rejected_by']:
                    message_lines.append(f'❌ رد شده توسط: {leave["rejected_by"]}')
            
            message = '\n'.join(message_lines)
            
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('start', '🏠 بازگشت')])
            ])
            
            await self._send_text_message(chat_id, message, keyboard)
            await asyncio.sleep(0.3)
    
    def _get_leave_progress(self, leave) -> str:
        """ساخت متن روند پیشرفت مرخصی"""
        steps = [
            ('۱. ثبت درخواست', True),
            ('۲. تأیید جایگزین', leave.replacement_approved),
            ('۳. تأیید مدیر', leave.status == 'approved'),
        ]
        
        progress_lines = []
        for step_name, completed in steps:
            if completed:
                progress_lines.append(f'  ✅ {step_name}')
            else:
                progress_lines.append(f'  ⬜ {step_name}')
        
        return '\n'.join(progress_lines)
    
    async def _handle_leave_type_selection(self, chat_id: str, user: RubikaUser, button_id: str) -> None:
        """پردازش انتخاب نوع مرخصی"""
        leave_type_map = {
            'leavetype_regular': 'regular',
            'leavetype_absence': 'absence',
            'leavetype_hourly': 'hourly',
            'leavetype_sick_leave': 'sick_leave',
        }
        
        leave_type = leave_type_map.get(button_id)
        if not leave_type:
            return
        
        # Update state (optimized with get_or_create_for_user)
        @_sync_db
        def update_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.get_or_create_for_user(user)
            state.update_step('date', {'leave_type': leave_type})
            return state
        
        await update_state()
        
        # Ask for date
        leave_type_labels = {
            'regular': 'مرخصی استحقاقی',
            'absence': 'غیبت',
            'hourly': 'مرخصی ساعتی',
            'sick_leave': 'مرخصی استعلاجی',
        }
        
        message_lines = [
            f'✅ نوع مرخصی: {leave_type_labels[leave_type]}',
            '',
            '📅 لطفاً تاریخ مرخصی را به فرمت شمسی وارد کنید:',
            '',
            'مثال: 1403/09/15',
            '',
            '💡 یا از دکمه زیر برای انصراف استفاده کنید:',
        ]
        
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
        ])
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _handle_shift_type_selection(self, chat_id: str, user: RubikaUser, button_id: str) -> None:
        """پردازش انتخاب نوع شیفت"""
        shift_type_map = {
            'shifttype_day': 'day',
            'shifttype_day2': 'day2',
            'shifttype_evening': 'evening',
            'shifttype_evening2': 'evening2',
            'shifttype_night': 'night',
            'shifttype_night2': 'night2',
        }
        
        shift_type = shift_type_map.get(button_id)
        if not shift_type:
            return
        
        # Update state
        @_sync_db
        def update_and_get_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.objects.get(rubika_user=user)
            state.update_step('next', {'shift_type': shift_type})
            return state.data.get('leave_type')
        
        leave_type = await update_and_get_state()
        
        # Determine next step based on leave type
        if leave_type == 'regular':
            # Need to select replacement
            await self._ask_for_replacement(chat_id, user)
        elif leave_type == 'hourly':
            # Need to enter hourly times
            await self._ask_for_hourly_times(chat_id, user)
        elif leave_type == 'sick_leave':
            await self._ask_for_medical_document(chat_id, user)
        else:
            # Ask for description
            await self._ask_for_description(chat_id, user)
    
    async def _handle_replacement_selection(self, chat_id: str, user: RubikaUser, button_id: str) -> None:
        """پردازش تایید/رد جایگزین"""
        if button_id == 'confirm_replacement':
            # Get pending replacement from state
            @_sync_db
            def confirm_replacement():
                from rubika_bot.models import LeaveRequestState
                state = LeaveRequestState.objects.get(rubika_user=user)
                pending_replacement_id = state.data.get('pending_replacement_id')
                if pending_replacement_id:
                    state.update_step('description', {'replacement_id': pending_replacement_id})
                    state.data.pop('pending_replacement_id', None)
                    state.save()
                    return True
                return False
            
            success = await confirm_replacement()
            if success:
                await self._ask_for_description(chat_id, user)
            else:
                message = '❌ خطا در تایید جایگزین. لطفاً دوباره تلاش کنید.'
                await self._send_text_message(chat_id, message)
                
        elif button_id == 'reject_replacement':
            # Ask for personnel code again
            message = '🔄 لطفاً کد پرسنلی صحیح جایگزین خود را وارد کنید:'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
    
    async def _ask_for_replacement(self, chat_id: str, user: RubikaUser) -> None:
        """درخواست کد پرسنلی جایگزین"""
        # Get user position info
        @_sync_db
        def get_user_position():
            from accounts.models import UserProfile
            try:
                profile = UserProfile.objects.select_related('position').get(user=user.user)
                if profile.position:
                    return profile.position.name
                return None
            except UserProfile.DoesNotExist:
                return None
        
        position_name = await get_user_position()
        
        # Update state to replacement step
        @_sync_db
        def update_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.objects.get(rubika_user=user)
            state.update_step('replacement_code')
        
        await update_state()
        
        # پیام درخواست کد پرسنلی
        message_lines = [
            '👤 انتخاب جایگزین',
            '',
        ]
        
        if position_name:
            message_lines.append(f'📌 سمت شما: {position_name}')
            message_lines.append('')
            message_lines.append('🔍 لطفاً کد پرسنلی جایگزین خود را وارد کنید:')
            message_lines.append('')
            message_lines.append('⚠️ توجه: جایگزین باید هم‌سمت شما باشد')
        else:
            message_lines.append('🔍 لطفاً کد پرسنلی جایگزین خود را وارد کنید:')
        
        message_lines.extend([
            '',
            'مثال: 12345',
            '',
            '💡 یا از دکمه زیر برای انصراف استفاده کنید:',
        ])
        
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
        ])
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _ask_for_hourly_times(self, chat_id: str, user: RubikaUser) -> None:
        """درخواست ساعات شروع و پایان برای مرخصی ساعتی"""
        @_sync_db
        def update_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.get_or_create_for_user(user)
            state.update_step('hourly_times')
        
        await update_state()
        
        message_lines = [
            '⏰ ساعات مرخصی ساعتی',
            '',
            'لطفاً ساعت شروع و پایان را به فرمت زیر وارد کنید:',
            '',
            'مثال: 08:00-12:00',
            '',
            '💡 یا از دکمه زیر برای انصراف استفاده کنید:',
        ]
        
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
        ])
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _ask_for_medical_document(self, chat_id: str, user: RubikaUser) -> None:
        """درخواست عکس برگ استعلاجی برای مرخصی استعلاجی"""
        @_sync_db
        def update_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.get_or_create_for_user(user)
            state.update_step('medical_document')
        
        await update_state()
        
        message_lines = [
            '🏥 مدارک پزشکی (برگ استعلاجی)',
            '',
            'لطفاً عکس برگ استعلاجی (نامه پزشک) خود را ارسال کنید:',
            '',
            '📸 می‌توانید عکس را از طریق گالری یا دوربین ارسال کنید',
            '',
            '⚠️ توجه: برای مرخصی استعلاجی، ارسال عکس برگ استعلاجی الزامی است.',
            '',
            '💡 یا از دکمه زیر برای انصراف استفاده کنید:',
        ]
        
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
        ])
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _ask_for_description(self, chat_id: str, user: RubikaUser) -> None:
        """درخواست توضیحات"""
        @_sync_db
        def update_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.get_or_create_for_user(user)
            state.update_step('description')
        
        await update_state()
        
        message_lines = [
            '📝 توضیحات',
            '',
            'لطفاً توضیحات خود را وارد کنید:',
            '',
            '(اختیاری - می‌توانید "رد" یا "skip" بنویسید)',
            '',
            '💡 یا از دکمه زیر برای انصراف استفاده کنید:',
        ]
        
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
        ])
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _handle_leave_request_input(self, chat_id: str, user: RubikaUser, text: str, leave_state) -> None:
        """پردازش ورودی متنی کاربر در فرایند درخواست مرخصی"""
        step = leave_state.step
        
        if step == 'date':
            await self._process_date_input(chat_id, user, text, leave_state)
        elif step == 'replacement_code':
            await self._process_replacement_code_input(chat_id, user, text, leave_state)
        elif step == 'voice_replacement_code':
            await self._process_voice_replacement_code_input(chat_id, user, text)
        elif step == 'hourly_times':
            await self._process_hourly_times_input(chat_id, user, text, leave_state)
        elif step == 'description':
            await self._process_description_input(chat_id, user, text, leave_state)
        elif step == 'medical_document':
            message = (
                '⚠️ برای مرخصی استعلاجی، ارسال عکس برگ استعلاجی الزامی است.\n\n'
                '📸 لطفاً عکس برگ استعلاجی خود را ارسال کنید (نه متن).'
            )
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
    
    async def _process_replacement_code_input(self, chat_id: str, user: RubikaUser, text: str, leave_state) -> None:
        """پردازش ورودی کد پرسنلی جایگزین"""
        # تبدیل اعداد فارسی و عربی به انگلیسی
        personnel_code = normalize_digits(text.strip())
        
        # اگر کاربر متصل نیست، فرایند را متوقف کن
        if not user.user:
            await _sync_db(leave_state.reset)()
            message = '⚠️ اتصال شما به حساب کاربری قطع شده است، بنابراین درخواست مرخصی شما لغو شد.\n\n🔗 لطفاً ابتدا دوباره به حساب خود متصل شوید و سپس درخواست جدید ثبت کنید.'
            buttons = self._build_command_keyboard(connected=False)
            await self._send_text_message(chat_id, message, buttons)
            return
        
        # Validate and find replacement
        @_sync_db
        def find_replacement():
            from django.contrib.auth.models import User
            from accounts.models import UserProfile
            
            try:
                # Get requester profile
                requester_profile = UserProfile.objects.select_related('position').get(user=user.user)
                
                # Find replacement by personnel code
                try:
                    replacement_profile = UserProfile.objects.select_related(
                        'user', 'position', 'section', 'part'
                    ).get(personnel_code=personnel_code)
                    
                    replacement_user = replacement_profile.user
                    
                    # Check if user is trying to select themselves
                    if replacement_user.id == user.user.id:
                        return None, 'self'
                    
                    # Check if user is active
                    if not replacement_user.is_active:
                        return None, 'inactive'
                    
                    # Check if same position
                    if requester_profile.position and replacement_profile.position:
                        if requester_profile.position.id != replacement_profile.position.id:
                            return {
                                'user': replacement_user,
                                'profile': replacement_profile,
                                'requester_position': requester_profile.position.name,
                                'replacement_position': replacement_profile.position.name,
                            }, 'different_position'
                    
                    # All checks passed
                    return {
                        'user': replacement_user,
                        'profile': replacement_profile,
                        'position': replacement_profile.position.name if replacement_profile.position else 'نامشخص',
                        'section': replacement_profile.section.name if replacement_profile.section else 'نامشخص',
                    }, 'valid'
                    
                except UserProfile.DoesNotExist:
                    return None, 'not_found'
                    
            except UserProfile.DoesNotExist:
                return None, 'no_profile'
        
        result, status = await find_replacement()
        
        # Handle different statuses
        if status == 'self':
            message = '❌ نمی‌توانید خودتان را به عنوان جایگزین انتخاب کنید.\n\nلطفاً کد پرسنلی فرد دیگری را وارد کنید:'
            await self._send_text_message(chat_id, message)
            return
            
        elif status == 'inactive':
            message = '❌ این کاربر غیرفعال است.\n\nلطفاً کد پرسنلی فرد دیگری را وارد کنید:'
            await self._send_text_message(chat_id, message)
            return
            
        elif status == 'not_found':
            message = f'❌ کد پرسنلی "{personnel_code}" یافت نشد.\n\nلطفاً کد صحیح را وارد کنید:'
            await self._send_text_message(chat_id, message)
            return
            
        elif status == 'no_profile':
            message = '❌ پروفایل شما یافت نشد. لطفاً با مدیر سیستم تماس بگیرید.'
            await self._send_text_message(chat_id, message)
            return
            
        elif status == 'different_position':
            # Show warning but allow selection
            replacement_user = result['user']
            full_name = replacement_user.get_full_name() or replacement_user.username
            
            message_lines = [
                '⚠️ هشدار: سمت متفاوت',
                '',
                f'👤 نام: {full_name}',
                f'📌 سمت شما: {result["requester_position"]}',
                f'📌 سمت جایگزین: {result["replacement_position"]}',
                '',
                '❓ آیا مطمئن هستید که این فرد را به عنوان جایگزین انتخاب می‌کنید؟',
            ]
            
            # Save pending replacement
            @_sync_db
            def save_pending():
                from rubika_bot.models import LeaveRequestState
                state = LeaveRequestState.objects.get(rubika_user=user)
                state.data['pending_replacement_id'] = replacement_user.id
                state.save()
            
            await save_pending()
            
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[
                    self._button('confirm_replacement', '✅ بله، تایید'),
                    self._button('reject_replacement', '❌ خیر، اصلاح')
                ]),
                KeypadRow(buttons=[self._button('cancel_leave', '🔙 انصراف')])
            ])
            
            await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
            return
            
        elif status == 'valid':
            # Show confirmation
            replacement_user = result['user']
            full_name = replacement_user.get_full_name() or replacement_user.username
            
            message_lines = [
                '✅ جایگزین یافت شد',
                '',
                f'👤 نام: {full_name}',
                f'📌 سمت: {result["position"]}',
                f'🏢 بخش: {result["section"]}',
                '',
                '❓ آیا این فرد صحیح است؟',
            ]
            
            # Save pending replacement
            @_sync_db
            def save_pending():
                from rubika_bot.models import LeaveRequestState
                state = LeaveRequestState.objects.get(rubika_user=user)
                state.data['pending_replacement_id'] = replacement_user.id
                state.save()
            
            await save_pending()
            
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[
                    self._button('confirm_replacement', '✅ بله، تایید'),
                    self._button('reject_replacement', '❌ خیر، اصلاح')
                ]),
                KeypadRow(buttons=[self._button('cancel_leave', '🔙 انصراف')])
            ])
            
            await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)

    async def _process_voice_replacement_code_input(self, chat_id: str, user: RubikaUser, text: str) -> None:
        """پردازش ورودی کد پرسنلی جایگزین در فرآیند صوتی"""
        personnel_code = normalize_digits(text.strip())

        # اگر کاربر متصل نیست، فرایند را متوقف کن
        if not user.user:
            @_sync_db
            def reset_voice_state():
                from rubika_bot.models import LeaveRequestState
                try:
                    state = LeaveRequestState.objects.get(rubika_user=user)
                    state.reset()
                except LeaveRequestState.DoesNotExist:
                    pass

            await reset_voice_state()
            message = '⚠️ اتصال شما به حساب کاربری قطع شده است، بنابراین درخواست مرخصی شما لغو شد.\n\n🔗 لطفاً ابتدا دوباره به حساب خود متصل شوید و سپس درخواست جدید ثبت کنید.'
            buttons = self._build_command_keyboard(connected=False)
            await self._send_text_message(chat_id, message, buttons)
            return

        @_sync_db
        def find_replacement():
            from django.contrib.auth.models import User
            from accounts.models import UserProfile
            try:
                requester_profile = UserProfile.objects.select_related('position').get(user=user.user)
                replacement_profile = UserProfile.objects.select_related(
                    'user', 'position', 'section'
                ).get(personnel_code=personnel_code)
                replacement_user = replacement_profile.user

                if replacement_user.id == user.user.id:
                    return None, 'self'
                if not replacement_user.is_active:
                    return None, 'inactive'

                full_name = replacement_user.get_full_name() or replacement_user.username
                position = replacement_profile.position.name if replacement_profile.position else 'نامشخص'
                return {'id': replacement_user.id, 'name': full_name, 'position': position}, 'valid'
            except UserProfile.DoesNotExist:
                return None, 'not_found'
            except Exception:
                return None, 'error'

        result, status = await find_replacement()

        if status == 'self':
            await self._send_text_message(chat_id, '❌ نمی‌توانید خودتان را به عنوان جایگزین انتخاب کنید.\n\nلطفاً کد پرسنلی فرد دیگری را وارد کنید:')
            return
        elif status == 'inactive':
            await self._send_text_message(chat_id, '❌ این کاربر غیرفعال است.\n\nلطفاً کد پرسنلی فرد دیگری را وارد کنید:')
            return
        elif status == 'not_found':
            await self._send_text_message(chat_id, f'❌ کد پرسنلی "{personnel_code}" یافت نشد.\n\nلطفاً کد صحیح را وارد کنید:')
            return
        elif status == 'error':
            await self._send_text_message(chat_id, '❌ خطا در جستجو. لطفاً دوباره تلاش کنید.')
            return

        # جایگزین یافت شد → ذخیره درخواست با جایگزین
        await self._save_voice_leave_request(chat_id, user, replacement_id=result['id'])

    async def _process_date_input(self, chat_id: str, user: RubikaUser, text: str, leave_state) -> None:
        """پردازش ورودی تاریخ"""
        import jdatetime
        
        # Validate date format
        try:
            # تبدیل اعداد فارسی و عربی به انگلیسی و حذف فضاها
            date_str = normalize_digits(text.strip()).replace(' ', '').replace('/', '-')
            
            if '-' in date_str:
                parts = date_str.split('-')
            else:
                raise ValueError("فرمت نامعتبر")
            
            if len(parts) != 3:
                raise ValueError("فرمت نامعتبر")
            
            year, month, day = map(int, parts)
            
            # Create jalali date
            jalali_date = jdatetime.date(year, month, day)
            gregorian_date = jalali_date.togregorian()

            # بررسی محدودیت تاریخ بر اساس تنظیمات ادمین
            from leave_reports.registration_window import validate_submission_date
            submission_error = await _sync_db(validate_submission_date)(gregorian_date)
            if submission_error:
                message = f'⚠️ {submission_error}'
                await self._send_text_message(chat_id, message)
                return

        except Exception as e:
            message = '❌ فرمت تاریخ نامعتبر است. لطفاً به فرمت زیر وارد کنید:\n\n1403/09/15\n\nیا 1403-09-15'
            await self._send_text_message(chat_id, message)
            return
        
        # Update state
        @_sync_db
        def update_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.objects.get(rubika_user=user)
            state.update_step('shift_type', {
                'date': gregorian_date.isoformat(),
                'date_jalali': f'{year}/{month:02d}/{day:02d}'
            })
        
        await update_state()
        
        # Ask for shift type
        message_lines = [
            f'✅ تاریخ: {year}/{month:02d}/{day:02d}',
            '',
            '🕐 لطفاً نوع شیفت خود را انتخاب کنید:',
        ]
        
        shift_types = [
            ('shifttype_day', 'روزکار اول'),
            ('shifttype_day2', 'روزکار دوم'),
            ('shifttype_evening', 'عصرکار اول'),
            ('shifttype_evening2', 'عصرکار دوم'),
            ('shifttype_night', 'شبکار اول'),
            ('shifttype_night2', 'شبکار دوم'),
        ]
        
        rows = [
            [shift_types[0], shift_types[1]],
            [shift_types[2], shift_types[3]],
            [shift_types[4], shift_types[5]],
            [('cancel_leave', '❌ انصراف')]
        ]
        
        keypad_rows = [KeypadRow(buttons=[self._button(bid, label) for bid, label in row]) for row in rows]
        keyboard = Keypad(rows=keypad_rows)
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _process_hourly_times_input(self, chat_id: str, user: RubikaUser, text: str, leave_state) -> None:
        """پردازش ورودی ساعات مرخصی ساعتی"""
        import re
        from datetime import time
        
        # تبدیل اعداد فارسی و عربی به انگلیسی
        normalized_text = normalize_digits(text.strip())
        
        # Parse time range (e.g., 08:00-12:00 or 08:00 - 12:00)
        time_pattern = r'(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})'
        match = re.match(time_pattern, normalized_text)
        
        if not match:
            message = '❌ فرمت ساعت نامعتبر است. لطفاً به فرمت زیر وارد کنید:\n\n08:00-12:00'
            await self._send_text_message(chat_id, message)
            return
        
        try:
            start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
            
            start_time = time(start_hour, start_minute)
            end_time = time(end_hour, end_minute)
            
            if start_time >= end_time:
                message = '⚠️ ساعت پایان باید بعد از ساعت شروع باشد.'
                await self._send_text_message(chat_id, message)
                return
            
            # Calculate hours
            from datetime import datetime, timedelta
            start_dt = datetime.combine(datetime.today(), start_time)
            end_dt = datetime.combine(datetime.today(), end_time)
            hours = int((end_dt - start_dt).total_seconds() / 3600)
            
        except ValueError:
            message = '❌ ساعت وارد شده نامعتبر است.'
            await self._send_text_message(chat_id, message)
            return
        
        # Update state
        @_sync_db
        def update_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.objects.get(rubika_user=user)
            state.update_step('description', {
                'start_time': start_time.isoformat(),
                'end_time': end_time.isoformat(),
                'leave_hours': hours
            })
        
        await update_state()
        await self._ask_for_description(chat_id, user)
    
    async def _handle_photo_message(self, chat_id: str, user: RubikaUser, message: Message, raw_payload: Dict[str, Any]) -> None:
        """پردازش پیام حاوی عکس در فرایند درخواست مرخصی"""
        logger.info(f"Handling photo message for chat {chat_id}, user: {user.chat_id}")
        print(f"[RUBIKA_BOT] Handling photo message for chat {chat_id}, user: {user.chat_id}", flush=True)
        import sys
        sys.stdout.flush()
        sys.stderr.flush()
        
        @_sync_db
        def get_leave_state():
            from rubika_bot.models import LeaveRequestState
            try:
                state = LeaveRequestState.objects.get(rubika_user=user)
                logger.info(f"Leave state found: step={state.step}, data={state.data}")
                return state
            except LeaveRequestState.DoesNotExist:
                logger.info(f"No leave state found for user {user.chat_id}")
                return None
        
        try:
            leave_state = await get_leave_state()

            if not leave_state or leave_state.step == 'idle':
                message_text = '⚠️ لطفاً ابتدا فرایند درخواست مرخصی را شروع کنید.\n\n💡 از منوی اصلی، گزینه "🏖️ درخواست مرخصی" را انتخاب کنید.'
                await self._send_text_message(chat_id, message_text)
                return

            if leave_state.step != 'medical_document':
                logger.info(f"User not in medical_document step, current step: {leave_state.step}")
                message_text = '⚠️ در حال حاضر در مرحله ارسال عکس برگ استعلاجی نیستید. لطفاً مراحل درخواست را به ترتیب طی کنید.'
                await self._send_text_message(chat_id, message_text)
                return

            # Send immediate acknowledgment
            await self._send_text_message(chat_id, '📥 در حال دریافت عکس برگ استعلاجی...')

            # Download and save the photo
            file_path = await self._download_photo(chat_id, message, raw_payload)

            if not file_path:
                logger.warning(f"Photo download failed for chat {chat_id}")
                retry_msg = (
                    '❌ دریافت عکس برگ استعلاجی با خطا مواجه شد.\n\n'
                    '📸 لطفاً عکس را مجدداً ارسال کنید (ارسال عکس برگ استعلاجی برای مرخصی استعلاجی الزامی است).'
                )
                keyboard = Keypad(rows=[
                    KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
                ])
                await self._send_text_message(chat_id, retry_msg, keyboard)
                return

            # Save file path to state
            @_sync_db
            def save_file_path():
                from rubika_bot.models import LeaveRequestState
                state = LeaveRequestState.objects.get(rubika_user=user)
                from_voice = bool(state.data.pop('from_voice', False))
                next_step = 'confirm' if from_voice else 'description'
                state.update_step(next_step, {'medical_document_path': file_path})
                return from_voice, state.data

            from_voice, data = await save_file_path()

            if from_voice:
                await self._send_text_message(chat_id, '✅ عکس برگ استعلاجی با موفقیت دریافت شد.')
                await self._show_leave_summary(chat_id, user, data)
            else:
                confirm_msg = (
                    '✅ عکس برگ استعلاجی با موفقیت دریافت شد.\n\n'
                    '📝 حالا لطفاً توضیحات خود را وارد کنید:\n\n'
                    '(اختیاری - می‌توانید "رد" یا "skip" بنویسید)'
                )
                keyboard = Keypad(rows=[
                    KeypadRow(buttons=[self._button('cancel_leave', '❌ انصراف')])
                ])
                await self._send_text_message(chat_id, confirm_msg, keyboard)
            
        except Exception as e:
            logger.exception(f"Error handling photo message: {e}")
            import sys
            print(f"[RUBIKA_BOT] EXCEPTION in _handle_photo_message: {type(e).__name__}: {str(e)}", file=sys.stderr, flush=True)
            import traceback
            print(f"[RUBIKA_BOT] Traceback: {traceback.format_exc()}", file=sys.stderr, flush=True)
            error_msg = f'❌ خطا در پردازش عکس: {str(e)}\n\nلطفاً دوباره تلاش کنید.'
            await self._send_text_message(chat_id, error_msg)
    
    async def _download_photo(self, chat_id: str, message: Message, raw_payload: Dict[str, Any]) -> Optional[str]:
        """دانلود عکس از پیام و ذخیره در فایل سیستم"""
        import os
        import uuid
        from django.conf import settings
        from pathlib import Path
        
        try:
            logger.info(f"Attempting to download photo for chat {chat_id}")
            print(f"[RUBIKA_BOT] Attempting to download photo for chat {chat_id}", flush=True)
            logger.debug(f"Message attributes: {dir(message)}")
            logger.debug(f"Raw payload keys: {list(raw_payload.keys()) if raw_payload else 'None'}")
            print(f"[RUBIKA_BOT] Message has file: {hasattr(message, 'file')}, file_inline: {hasattr(message, 'file_inline')}, media: {hasattr(message, 'media')}", flush=True)
            
            # ========== STEP 1: Extract Info ==========
            file_id = None
            file_name = None
            file_hash = None
            
            # Try to get file info from message (rubpy uses message.file)
            if hasattr(message, 'file') and message.file:
                file_obj = message.file
                file_id = getattr(file_obj, 'file_id', None) or getattr(file_obj, 'id', None)
                file_name = getattr(file_obj, 'file_name', None)
                file_hash = getattr(file_obj, 'access_hash_rec', None) or getattr(file_obj, 'access_hash', None)
                logger.debug(f"From message.file: file_id={file_id}, file_name={file_name}, file_hash={file_hash}")
            elif hasattr(message, 'file_inline') and message.file_inline:
                file_inline_obj = message.file_inline
                file_id = getattr(file_inline_obj, 'file_id', None) or getattr(file_inline_obj, 'id', None) or getattr(file_inline_obj, 'file_id_inline', None)
                file_name = getattr(file_inline_obj, 'file_name', None)
                file_hash = getattr(file_inline_obj, 'access_hash_rec', None) or getattr(file_inline_obj, 'access_hash', None)
                logger.debug(f"From message.file_inline: file_id={file_id}, file_name={file_name}, file_hash={file_hash}")
            elif hasattr(message, 'media') and message.media:
                media_obj = message.media
                file_id = getattr(media_obj, 'file_id', None) or getattr(media_obj, 'id', None)
                file_name = getattr(media_obj, 'file_name', None)
                file_hash = getattr(media_obj, 'access_hash_rec', None) or getattr(media_obj, 'access_hash', None)
                logger.debug(f"From message.media: file_id={file_id}, file_name={file_name}, file_hash={file_hash}")
            
            # Try from raw_payload (correct structure: raw_payload["update"]["new_message"])
            if not file_id and raw_payload:
                update_data = raw_payload.get('update', {})
                msg_data = update_data.get('new_message', {})
                if not msg_data:
                    msg_data = raw_payload.get('message', {})
                logger.debug(f"Message data keys: {list(msg_data.keys()) if isinstance(msg_data, dict) else 'Not a dict'}")
                
                # Try file, file_inline, or media
                file_inline = None
                if isinstance(msg_data, dict):
                    file_inline = msg_data.get('file') or msg_data.get('file_inline') or msg_data.get('media')
                if file_inline:
                    file_id = file_inline.get('file_id') or file_inline.get('id') or file_inline.get('file_id_inline')
                    file_name = file_inline.get('file_name')
                    file_hash = file_inline.get('access_hash_rec') or file_inline.get('access_hash')
                    logger.debug(f"From raw_payload file: file_id={file_id}, file_name={file_name}, file_hash={file_hash}")
                
                # Also try direct fields in message
                if not file_id and isinstance(msg_data, dict):
                    file_id = msg_data.get('file_id') or msg_data.get('id')
                    file_name = msg_data.get('file_name')
                    file_hash = msg_data.get('access_hash_rec') or msg_data.get('access_hash')
                    logger.debug(f"From raw_payload message direct: file_id={file_id}, file_name={file_name}, file_hash={file_hash}")
            
            if not file_id:
                logger.warning(f"No file_id found in message for chat {chat_id}")
                return None
            
            logger.info(f"Found file_id: {file_id}, file_name: {file_name}, file_hash: {file_hash}")
            print(f"[RUBIKA_BOT] Found file_id: {file_id}, file_name: {file_name}", flush=True)
            
            # Check if access_hash is missing
            access_hash_missing = (file_hash is None or file_hash == '') and file_id is not None
            
            # Generate unique filename
            if not file_name:
                file_name = f"medical_doc_{uuid.uuid4().hex[:8]}.jpg"
            else:
                # Ensure unique filename
                ext = os.path.splitext(file_name)[1] or '.jpg'
                file_name = f"medical_doc_{uuid.uuid4().hex[:8]}{ext}"
            
            # Create directory if not exists
            media_root = Path(settings.MEDIA_ROOT)
            medical_docs_dir = media_root / 'leave_medical_docs'
            medical_docs_dir.mkdir(parents=True, exist_ok=True)
            
            file_path = medical_docs_dir / file_name
            
            downloaded_content = None
            download_error = None
            
            # ========== STEP 2: Smart Fetch ==========
            # If access_hash is missing, SKIP immediate download and fetch full message first
            if access_hash_missing:
                logger.info("access_hash is missing. Skipping immediate download and fetching full message first.")
                print(f"[RUBIKA_BOT] access_hash missing - will fetch full message first", flush=True)
                
                # Extract message_id and sender_id
                message_id = getattr(message, 'message_id', None)
                if not message_id and raw_payload:
                    msg_data = raw_payload.get('message', {})
                    message_id = msg_data.get('message_id')
                
                # Extract sender_id from raw_payload or message object
                sender_id = None
                if raw_payload:
                    msg_data = raw_payload.get('message', {})
                    sender_id = msg_data.get('sender_id')
                    # Also try from user.guid if sender_id is not available
                    if not sender_id:
                        user_data = msg_data.get('user', {})
                        if isinstance(user_data, dict):
                            sender_id = user_data.get('guid')
                
                # Try from message object
                if not sender_id:
                    sender_id = getattr(message, 'sender_id', None) or getattr(message, 'author_guid', None)
                
                logger.info(f"Fetching full message. chat_id={chat_id}, sender_id={sender_id}, message_id={message_id}")
                print(f"[RUBIKA_BOT] Fetching full message. chat_id={chat_id}, sender_id={sender_id}, message_id={message_id}", flush=True)
                
                if not message_id:
                    logger.error("Cannot fetch full message: missing message_id")
                    print(f"[RUBIKA_BOT] ERROR: Cannot fetch full message - missing message_id", flush=True)
                    return None
                
                # BotClient doesn't have get_messages - skip fetching and try download directly with file_id
                logger.info(f"BotClient has no get_messages - attempting direct download with file_id={file_id}")
                print(f"[RUBIKA_BOT] Skipping full message fetch (BotClient limitation) - using file_id directly", flush=True)
            
            # ========== STEP 3: Download ==========
            # BotClient: use download_file(file_id) or get_file(file_id) → URL download
            
            # Method 1: BotClient.download_file(file_id, save_as=path)
            try:
                if hasattr(self.client, 'download_file'):
                    logger.info(f"Trying client.download_file(file_id={file_id})")
                    print(f"[RUBIKA_BOT] Trying download_file for {file_id}", flush=True)
                    result = await self.client.download_file(file_id, save_as=str(file_path))
                    if result:
                        if isinstance(result, bytes):
                            with open(file_path, 'wb') as f:
                                f.write(result)
                        downloaded_content = True
                        logger.info("Successfully downloaded using download_file")
                        print(f"[RUBIKA_BOT] Successfully downloaded using download_file", flush=True)
            except Exception as e:
                download_error = str(e)
                logger.warning(f"Error with download_file: {e}")
                print(f"[RUBIKA_BOT] ERROR with download_file: {e}", flush=True)
            
            # Method 2: BotClient.get_file(file_id) → URL → aiohttp download
            if not downloaded_content:
                try:
                    if hasattr(self.client, 'get_file'):
                        logger.info(f"Trying get_file → URL download")
                        print(f"[RUBIKA_BOT] Trying get_file for URL download", flush=True)
                        download_url = await self.client.get_file(file_id)
                        if download_url:
                            import aiohttp
                            async with aiohttp.ClientSession() as session:
                                async with session.get(download_url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                                    if resp.status == 200:
                                        with open(file_path, 'wb') as f:
                                            async for chunk in resp.content.iter_chunked(65536):
                                                f.write(chunk)
                                        downloaded_content = True
                                        logger.info("Successfully downloaded using get_file → URL")
                                        print(f"[RUBIKA_BOT] Successfully downloaded using get_file → URL", flush=True)
                except Exception as e:
                    if not download_error:
                        download_error = str(e)
                    logger.warning(f"Error with get_file → URL: {e}")
                    print(f"[RUBIKA_BOT] ERROR with get_file → URL: {e}", flush=True)
            
            # ========== STEP 4: Verify & return relative path ==========
            if downloaded_content and os.path.exists(file_path) and os.path.getsize(file_path) > 0:
                relative_path = str(Path('leave_medical_docs') / file_name)
                logger.info(f"File saved successfully: {relative_path}")
                print(f"[RUBIKA_BOT] File saved successfully: {relative_path}", flush=True)
                return relative_path
            
            # Log final failure
            logger.error(f"Failed to download file. file_id: {file_id}, file_hash: {file_hash}, error: {download_error}")
            print(f"[RUBIKA_BOT] ERROR: Failed to download photo for chat {chat_id}", flush=True)
            print(f"[RUBIKA_BOT] ERROR: file_id={file_id}, file_hash={file_hash}, error={download_error}", flush=True)
            return None
            
        except Exception as e:
            logger.exception(f"Error in _download_photo: {e}")
            print(f"[RUBIKA_BOT] EXCEPTION in _download_photo: {e}", flush=True)
            return None

    # =====================================================================
    # پردازش پیام صوتی - درخواست مرخصی صوتی با Gemini AI
    # =====================================================================

    async def _handle_voice_message(self, chat_id: str, user: RubikaUser, message: Message, raw_payload: Dict[str, Any]) -> None:
        """پردازش پیام صوتی - تبدیل گفتار به متن با Whisper و استخراج JSON با Gemini"""
        logger.info(f"Handling voice message for chat {chat_id}, user: {user.chat_id}")
        print(f"[RUBIKA_BOT] Handling voice message for chat {chat_id}", flush=True)

        @_sync_db
        def get_leave_state():
            from rubika_bot.models import LeaveRequestState
            try:
                return LeaveRequestState.objects.get(rubika_user=user)
            except LeaveRequestState.DoesNotExist:
                return None

        leave_state = await get_leave_state()

        # بررسی آیا کاربر در فلوی مرخصی صوتی است
        if not leave_state or leave_state.step not in ('voice_pending', 'voice_confirm'):
            if user.user:
                await self._send_text_message(
                    chat_id,
                    '🎙️ برای ارسال درخواست مرخصی صوتی، ابتدا دکمه «درخواست مرخصی صوتی» را فشار دهید.'
                )
            else:
                await self._send_text_message(
                    chat_id,
                    '⚠️ برای استفاده از این قابلیت، ابتدا باید به حساب کاربری خود متصل شوید.'
                )
            return

        # اگر در مرحله voice_confirm است و صوت جدید فرستاده، به voice_pending برگرد
        if leave_state.step == 'voice_confirm':
            @_sync_db
            def reset_to_pending():
                from rubika_bot.models import LeaveRequestState
                state = LeaveRequestState.objects.get(rubika_user=user)
                state.update_step('voice_pending')
            await reset_to_pending()

        await self._send_text_message(chat_id, '⏳ در حال پردازش پیام صوتی...')

        # مرحله ۱: دانلود فایل صوتی
        voice_path = await self._download_voice(chat_id, message, raw_payload)
        if not voice_path:
            await self._send_text_message(
                chat_id,
                '❌ خطا در دانلود فایل صوتی.\n\nلطفاً دوباره پیام صوتی خود را ارسال کنید.'
            )
            return

        # مرحله ۲: تبدیل گفتار به متن با faster-whisper
        try:
            import os
            from django.conf import settings

            full_path = os.path.join(settings.MEDIA_ROOT, voice_path)

            await self._send_text_message(chat_id, '🎤 در حال تبدیل گفتار به متن...')

            from core.stt_service import transcribe_audio, LEAVE_PROMPT_FA

            transcribed_text = await _sync_db(lambda: transcribe_audio(
                audio_path=full_path,
                language='fa',
                initial_prompt=LEAVE_PROMPT_FA,
            ))()

            if not transcribed_text:
                await self._send_text_message(
                    chat_id,
                    '❌ نتوانستم متن پیام صوتی را تشخیص دهم.\n\nلطفاً واضح‌تر صحبت کنید یا دوباره ارسال کنید.'
                )
                return

            logger.info(f"Voice transcribed for chat {chat_id}: {transcribed_text[:100]}...")
            print(f"[RUBIKA_BOT] Transcribed: {transcribed_text[:150]}", flush=True)

            # نمایش متن تشخیص داده شده به کاربر
            await self._send_text_message(
                chat_id,
                f'📝 متن تشخیص داده شده:\n«{transcribed_text}»\n\n⏳ در حال استخراج اطلاعات مرخصی...'
            )

        except ImportError:
            await self._send_text_message(
                chat_id,
                '❌ سرویس تبدیل گفتار در دسترس نیست.\n\nلطفاً از درخواست متنی استفاده کنید.'
            )
            return
        except Exception as e:
            logger.exception(f"STT error: {e}")
            print(f"[RUBIKA_BOT] STT Error: {e}", flush=True)
            await self._send_text_message(
                chat_id,
                '❌ خطا در تبدیل گفتار به متن.\n\nلطفاً دوباره تلاش کنید.'
            )
            return

        # مرحله ۳: استخراج اطلاعات مرخصی با Gemini (فقط متن)
        try:
            today_jalali = ''
            try:
                import jdatetime
                today_jalali = jdatetime.date.today().strftime('%Y/%m/%d')
            except Exception:
                pass

            extraction_prompt = f"""شما یک دستیار هوش مصنوعی هستید که اطلاعات درخواست مرخصی را از متن استخراج می‌کنید.

متن زیر را بخوانید و اطلاعات مرخصی را استخراج کنید:

«{transcribed_text}»

تاریخ امروز: {today_jalali}

اطلاعات قابل استخراج:
- نوع مرخصی:
  - regular = مرخصی استحقاقی
  - absence = غیبت
  - hourly = مرخصی ساعتی
  - sick_leave = مرخصی استعلاجی
- تاریخ مرخصی (به فرمت شمسی YYYY/MM/DD)
- نوع شیفت:
  - day = روزکار اول
  - day2 = روزکار دوم
  - evening = عصرکار اول
  - evening2 = عصرکار دوم
  - night = شبکار اول
  - night2 = شبکار دوم
- ساعت شروع (فقط برای مرخصی ساعتی، فرمت HH:MM)
- ساعت پایان (فقط برای مرخصی ساعتی، فرمت HH:MM)
- توضیحات (اختیاری)

قوانین مهم:
1. اگر کاربر تاریخ نگفت، امروز ({today_jalali}) را قرار دهید
2. اگر کاربر شیفت نگفت، مقدار null قرار دهید
3. اگر نوع مرخصی مشخص نبود، regular قرار دهید
4. تاریخ حتماً باید به فرمت شمسی YYYY/MM/DD باشد
5. فقط و فقط خروجی JSON معتبر برگردانید

خروجی JSON:
{{"leave_type": "regular", "shift_date": "{today_jalali}", "shift_type": null, "start_time": null, "end_time": null, "description": ""}}

اگر هیچ اطلاعات مرخصی قابل استخراج نبود:
{{"error": "متن تشخیص داده شده شامل اطلاعات مرخصی نیست"}}"""

            from core.ai_service import get_ai_service
            ai_service = get_ai_service()

            result = ai_service.generate_json(
                prompt=extraction_prompt,
                system_prompt="شما یک دستیار هوشمند هستید که فقط JSON معتبر برمی‌گردانید.",
                temperature=0.1
            )

            if not result:
                await self._send_text_message(
                    chat_id,
                    '❌ خطا در استخراج اطلاعات مرخصی.\n\nمتن تشخیص داده شده:\n'
                    f'«{transcribed_text}»\n\n'
                    'لطفاً دوباره پیام صوتی ارسال کنید.'
                )
                return

            if 'error' in result:
                await self._send_text_message(
                    chat_id,
                    f'❌ {result["error"]}\n\n'
                    f'متن تشخیص داده شده:\n«{transcribed_text}»\n\n'
                    'لطفاً پیام صوتی جدیدی با اطلاعات مرخصی ارسال کنید.'
                )
                return

            # اعتبارسنجی و ذخیره اطلاعات
            await self._process_voice_leave_data(chat_id, user, result)

        except Exception as e:
            logger.exception(f"Error extracting leave data: {e}")
            print(f"[RUBIKA_BOT] Extraction Error: {e}", flush=True)
            await self._send_text_message(
                chat_id,
                '❌ خطا در پردازش پیام صوتی.\n\nلطفاً دوباره تلاش کنید.'
            )

    async def _download_voice(self, chat_id: str, message: Message, raw_payload: Dict[str, Any]) -> Optional[str]:
        """دانلود فایل صوتی از پیام

        نکته مهم: rubpy DictLike کلیدهای ناشناخته (مثل file_inline) را از JSON اولیه حذف می‌کند،
        بنابراین message.file_inline همیشه None است. اطلاعات فایل باید از raw_payload استخراج شود.
        """
        import os
        import uuid
        from django.conf import settings
        from pathlib import Path

        try:
            logger.info(f"Attempting to download voice for chat {chat_id}")
            print(f"[RUBIKA_BOT] Attempting to download voice for chat {chat_id}", flush=True)

            # استخراج اطلاعات فایل از raw_payload (ساختار صحیح)
            # ساختار: raw_payload["update"]["new_message"]["file_inline"] = {"type": "Voice", "file_id": "...", ...}
            raw_msg_data = {}
            if raw_payload:
                update_data = raw_payload.get('update', {})
                raw_msg_data = update_data.get('new_message', {})
                if not raw_msg_data:
                    raw_msg_data = raw_payload.get('message', {})

            # استخراج file_obj از منابع مختلف
            file_obj = None

            # روش ۱: از raw_payload (دقیق‌ترین)
            if isinstance(raw_msg_data, dict):
                file_obj = (
                    raw_msg_data.get('file_inline')
                    or raw_msg_data.get('file')
                    or raw_msg_data.get('media')
                )
                if file_obj:
                    logger.debug(f"File object from raw_payload: {file_obj}")

            # روش ۲: از Message object (فقط field file وجود دارد)
            if not file_obj and hasattr(message, 'file') and message.file:
                file_obj = message.file
                logger.debug("File object from message.file")

            # روش ۳: از fetched full message (اگر get_messages قبلاً فراخوانی شده)
            if not file_obj and hasattr(message, 'file') and message.file:
                file_obj = message.file

            if not file_obj:
                logger.warning(f"No file object found for voice message in chat {chat_id}")
                print(f"[RUBIKA_BOT] WARNING: No file object for voice in chat {chat_id}", flush=True)
                return None

            # استخراج file_id و access_hash
            file_id = None
            access_hash = None
            file_name_from_raw = None

            if isinstance(file_obj, dict):
                file_id = file_obj.get('file_id') or file_obj.get('id')
                access_hash = file_obj.get('access_hash_rec') or file_obj.get('access_hash')
                file_name_from_raw = file_obj.get('file_name')
            else:
                file_id = getattr(file_obj, 'file_id', None) or getattr(file_obj, 'id', None)
                access_hash = getattr(file_obj, 'access_hash_rec', None) or getattr(file_obj, 'access_hash', None)
                file_name_from_raw = getattr(file_obj, 'file_name', None)

            if not file_id:
                logger.warning(f"No file_id found for voice in chat {chat_id}")
                return None

            # تعیین پسوند فایل از file_name یا mime type
            ext = '.ogg'
            if file_name_from_raw:
                ext_from_name = os.path.splitext(str(file_name_from_raw))[1]
                if ext_from_name:
                    ext = ext_from_name
            else:
                mime = None
                if isinstance(file_obj, dict):
                    mime = file_obj.get('mime')
                else:
                    mime = getattr(file_obj, 'mime', None)
                if mime:
                    mime_to_ext = {'mp3': '.mp3', 'wav': '.wav', 'm4a': '.m4a', 'aac': '.aac', 'opus': '.ogg', 'ogg': '.ogg'}
                    ext = mime_to_ext.get(mime, '.ogg')

            file_name = f"voice_{uuid.uuid4().hex[:8]}{ext}"

            # ساخت دایرکتوری
            media_root = Path(settings.MEDIA_ROOT)
            voice_dir = media_root / 'voice_messages'
            voice_dir.mkdir(parents=True, exist_ok=True)
            file_path = voice_dir / file_name

            # اگر access_hash موجود نیست، پیام کامل رو بگیر
            if access_hash is None or access_hash == '':
                message_id = None
                sender_id = None

                # استخراج message_id
                if isinstance(raw_msg_data, dict):
                    message_id = raw_msg_data.get('message_id')
                if not message_id:
                    msg_id_obj = getattr(message, 'message_id', None)
                    if isinstance(msg_id_obj, MessageId):
                        message_id = msg_id_obj.message_id
                    elif msg_id_obj:
                        message_id = msg_id_obj

                # استخراج sender_id
                if isinstance(raw_msg_data, dict):
                    sender_id = raw_msg_data.get('sender_id')
                    if not sender_id:
                        user_data = raw_msg_data.get('user', {})
                        if isinstance(user_data, dict):
                            sender_id = user_data.get('guid')
                if not sender_id:
                    sender_id = getattr(message, 'sender_id', None) or getattr(message, 'author_guid', None)

                if message_id:
                    use_id = chat_id
                    if str(chat_id).startswith('b0') and sender_id:
                        use_id = sender_id

                    # BotClient doesn't have get_messages - skip fetching and try download directly
                    logger.info(f"BotClient has no get_messages - using file_id={file_id} directly for download")
                    print(f"[RUBIKA_BOT] Skipping full message fetch for voice (BotClient limitation) - using file_id directly", flush=True)

            # دانلود فایل
            downloaded_content = None

            # روش 1: BotClient.download_file(file_id, save_as=path) - متود اصلی Bot API
            try:
                if hasattr(self.client, 'download_file'):
                    logger.info(f"Download method 1: download_file(file_id={file_id})")
                    print(f"[RUBIKA_BOT] Download method 1: download_file for {file_id}", flush=True)
                    result = await self.client.download_file(file_id, save_as=str(file_path))
                    if result:
                        if isinstance(result, bytes):
                            with open(file_path, 'wb') as f:
                                f.write(result)
                        # result could be file path string
                        downloaded_content = True
            except Exception as e:
                logger.warning(f"Download method 1 failed: {e}")
                print(f"[RUBIKA_BOT] Download method 1 failed: {e}", flush=True)

            # روش 2: BotClient.get_file(file_id) → URL → aiohttp download
            if not downloaded_content:
                try:
                    if hasattr(self.client, 'get_file'):
                        logger.info(f"Download method 2: get_file → URL download")
                        print(f"[RUBIKA_BOT] Download method 2: get_file for {file_id}", flush=True)
                        download_url = await self.client.get_file(file_id)
                        if download_url:
                            import aiohttp
                            async with aiohttp.ClientSession() as session:
                                async with session.get(download_url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                                    if resp.status == 200:
                                        with open(file_path, 'wb') as f:
                                            async for chunk in resp.content.iter_chunked(65536):
                                                f.write(chunk)
                                        downloaded_content = True
                except Exception as e:
                    logger.warning(f"Download method 2 failed: {e}")
                    print(f"[RUBIKA_BOT] Download method 2 failed: {e}", flush=True)

            # روش 3: client.download (User API style - for compatibility)
            if not downloaded_content:
                try:
                    if hasattr(self.client, 'download'):
                        downloaded_content = await self.client.download(file_obj, save_as=str(file_path))
                        if downloaded_content and not os.path.exists(file_path):
                            with open(file_path, 'wb') as f:
                                if isinstance(downloaded_content, bytes):
                                    f.write(downloaded_content)
                            downloaded_content = True
                        elif downloaded_content:
                            downloaded_content = True
                except Exception as e:
                    logger.warning(f"Download method 3 failed: {e}")
                    print(f"[RUBIKA_BOT] Download method 3 failed: {e}", flush=True)

            if downloaded_content and os.path.exists(file_path) and os.path.getsize(file_path) > 0:
                relative_path = str(Path('voice_messages') / file_name)
                logger.info(f"Voice file saved: {relative_path}")
                print(f"[RUBIKA_BOT] Voice saved: {relative_path}", flush=True)
                return relative_path

            logger.error(f"Failed to download voice for chat {chat_id}. file_id={file_id}")
            return None

        except Exception as e:
            logger.exception(f"Error in _download_voice: {e}")
            print(f"[RUBIKA_BOT] Error downloading voice: {e}", flush=True)
            return None

    async def _process_voice_leave_data(self, chat_id: str, user: RubikaUser, data: dict) -> None:
        """پردازش و اعتبارسنجی اطلاعات استخراج شده از پیام صوتی"""
        import jdatetime
        from datetime import timedelta

        leave_type = data.get('leave_type', 'regular')
        shift_date_str = data.get('shift_date', '')
        shift_type = data.get('shift_type')
        start_time = data.get('start_time')
        end_time = data.get('end_time')
        description = data.get('description', '')

        # اعتبارسنجی نوع مرخصی
        valid_leave_types = ['regular', 'absence', 'hourly', 'sick_leave']
        if leave_type not in valid_leave_types:
            leave_type = 'regular'

        # اعتبارسنجی تاریخ شمسی
        try:
            date_parts = shift_date_str.replace('-', '/').split('/')
            if len(date_parts) == 3:
                year, month, day = int(date_parts[0]), int(date_parts[1]), int(date_parts[2])
                jalali_date = jdatetime.date(year, month, day)
                gregorian_date = jalali_date.togregorian()

                # بررسی مهلت ثبت بر اساس تنظیمات ادمین
                from leave_reports.registration_window import validate_submission_date
                submission_error = await _sync_db(validate_submission_date)(gregorian_date)
                if submission_error:
                    await self._send_text_message(
                        chat_id,
                        f'⚠️ {submission_error}\n\n'
                        f'لطفاً پیام صوتی جدیدی با تاریخ مناسب ارسال کنید.'
                    )
                    return

                date_jalali = f'{year}/{month:02d}/{day:02d}'
                date_gregorian = gregorian_date.isoformat()
            else:
                raise ValueError("فرمت تاریخ نامعتبر")
        except Exception as e:
            await self._send_text_message(
                chat_id,
                f'❌ تاریخ استخراج شده نامعتبر است: «{shift_date_str}»\n\n'
                f'لطفاً پیام صوتی جدیدی با تاریخ صحیح ارسال کنید.'
            )
            return

        # اعتبارسنجی نوع شیفت
        valid_shift_types = ['day', 'day2', 'evening', 'evening2', 'night', 'night2']
        if shift_type and shift_type not in valid_shift_types:
            shift_type = None

        # تشخیص خودکار شیفت و گروه کاری از shift_manager
        work_group = None
        if not shift_type:
            try:
                from shift_manager.utils import get_shift_for_date
                shift_name_to_code = {
                    'روزکار اول': 'day', 'روزکار دوم': 'day2',
                    'عصرکار اول': 'evening', 'عصرکار دوم': 'evening2',
                    'شب کار اول': 'night', 'شب کار دوم': 'night2',
                }

                @_sync_db
                def get_user_shift():
                    django_user = user.user if hasattr(user, 'user') else None
                    if django_user and hasattr(django_user, 'userprofile'):
                        profile = django_user.userprofile
                        result = get_shift_for_date(gregorian_date, profile)
                        persian_shift = result.get('user_group_shift')
                        detected_group = result.get('user_group')
                        detected_code = shift_name_to_code.get(persian_shift) if persian_shift else None
                        return detected_code, detected_group, persian_shift
                    return None, None, None

                shift_type, work_group, persian_shift = await get_user_shift()
                if shift_type:
                    logger.info(f"Auto-detected shift: {persian_shift} ({shift_type}), group: {work_group}")
                    print(f"[RUBIKA_BOT] Auto-detected shift: {persian_shift} ({shift_type}), group: {work_group}", flush=True)
                else:
                    logger.warning(f"Could not auto-detect shift for user {user}")
            except Exception as e:
                logger.warning(f"Error auto-detecting shift: {e}")

        # ذخیره در state
        leave_data = {
            'leave_type': leave_type,
            'date': date_gregorian,
            'date_jalali': date_jalali,
            'shift_type': shift_type,
            'work_group': work_group or '',
            'start_time': start_time,
            'end_time': end_time,
            'description': description or '',
        }

        # محاسبه ساعات برای مرخصی ساعتی
        if leave_type == 'hourly' and start_time and end_time:
            try:
                from datetime import time as dt_time, datetime
                st = dt_time.fromisoformat(start_time)
                et = dt_time.fromisoformat(end_time)
                if st >= et:
                    await self._send_text_message(
                        chat_id,
                        '⚠️ ساعت پایان باید بعد از ساعت شروع باشد.\n\nلطفاً پیام صوتی جدیدی ارسال کنید.'
                    )
                    return
                start_dt = datetime.combine(datetime.today(), st)
                end_dt = datetime.combine(datetime.today(), et)
                leave_hours = int((end_dt - start_dt).total_seconds() / 3600)
                leave_data['leave_hours'] = leave_hours
            except Exception:
                pass

        @_sync_db
        def save_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.objects.get(rubika_user=user)
            state.update_step('voice_confirm', leave_data)
            return state.data

        saved_data = await save_state()

        # نمایش خلاصه و درخواست تایید
        await self._show_voice_leave_summary(chat_id, user, saved_data)

    async def _show_voice_leave_summary(self, chat_id: str, user: RubikaUser, data: dict) -> None:
        """نمایش خلاصه درخواست مرخصی صوتی"""
        leave_type_labels = {
            'regular': 'مرخصی استحقاقی',
            'absence': 'غیبت',
            'hourly': 'مرخصی ساعتی',
            'sick_leave': 'مرخصی استعلاجی',
        }
        shift_type_labels = {
            'day': 'روزکار اول',
            'day2': 'روزکار دوم',
            'evening': 'عصرکار اول',
            'evening2': 'عصرکار دوم',
            'night': 'شبکار اول',
            'night2': 'شبکار دوم',
        }

        message_lines = [
            '📋 خلاصه درخواست مرخصی (استخراج شده از پیام صوتی)',
            '',
            f'📌 نوع: {leave_type_labels.get(data.get("leave_type"), "نامشخص")}',
            f'📅 تاریخ: {data.get("date_jalali", "نامشخص")}',
        ]

        if data.get('shift_type'):
            message_lines.append(f'🕐 شیفت: {shift_type_labels.get(data.get("shift_type"), "نامشخص")}')

        if data.get('leave_type') == 'hourly' and data.get('start_time') and data.get('end_time'):
            message_lines.append(f'⏰ ساعات: {data.get("start_time")} تا {data.get("end_time")} ({data.get("leave_hours", 0)} ساعت)')

        if data.get('description'):
            message_lines.append(f'📝 توضیحات: {data.get("description")}')

        message_lines.extend([
            '',
            '✅ آیا اطلاعات صحیح است؟',
        ])

        keyboard = Keypad(rows=[
            KeypadRow(buttons=[
                self._button('voice_confirm_leave', '✅ تایید و انتخاب جایگزین'),
                self._button('voice_edit_leave', '✏️ ارسال مجدد صوتی'),
                self._button('cancel_leave', '❌ انصراف')
            ])
        ])

        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)

    async def _process_description_input(self, chat_id: str, user: RubikaUser, text: str, leave_state) -> None:
        """پردازش ورودی توضیحات و نمایش خلاصه"""
        # Check if user wants to skip
        if text.lower().strip() in ['رد', 'skip', 'pass', '-']:
            description = ''
        else:
            description = text.strip()
        
        # Update state
        @_sync_db
        def update_state():
            from rubika_bot.models import LeaveRequestState
            state = LeaveRequestState.objects.get(rubika_user=user)
            state.update_step('confirm', {'description': description})
            return state.data
        
        data = await update_state()
        
        # Show summary
        await self._show_leave_summary(chat_id, user, data)
    
    async def _show_leave_summary(self, chat_id: str, user: RubikaUser, data: dict) -> None:
        """نمایش خلاصه درخواست مرخصی"""
        leave_type_labels = {
            'regular': 'مرخصی استحقاقی',
            'absence': 'غیبت',
            'hourly': 'مرخصی ساعتی',
            'sick_leave': 'مرخصی استعلاجی',
        }
        
        shift_type_labels = {
            'day': 'روزکار اول',
            'day2': 'روزکار دوم',
            'evening': 'عصرکار اول',
            'evening2': 'عصرکار دوم',
            'night': 'شبکار اول',
            'night2': 'شبکار دوم',
        }
        
        message_lines = [
            '📋 خلاصه درخواست مرخصی',
            '',
            f'📌 نوع: {leave_type_labels.get(data.get("leave_type"), "نامشخص")}',
            f'📅 تاریخ: {data.get("date_jalali", "نامشخص")}',
            f'🕐 شیفت: {shift_type_labels.get(data.get("shift_type"), "نامشخص")}',
        ]
        
        # Add hourly details if applicable
        if data.get('leave_type') == 'hourly':
            message_lines.append(f'⏰ ساعات: {data.get("start_time", "")} تا {data.get("end_time", "")} ({data.get("leave_hours", 0)} ساعت)')
        
        # Add replacement if applicable
        if data.get('replacement_id'):
            @_sync_db
            def get_replacement_name():
                from django.contrib.auth.models import User
                try:
                    rep = User.objects.get(id=data['replacement_id'])
                    return rep.get_full_name() or rep.username
                except User.DoesNotExist:
                    return 'نامشخص'
            
            rep_name = await get_replacement_name()
            message_lines.append(f'👤 جایگزین: {rep_name}')
        
        # Add medical document if exists
        if data.get('medical_document_path'):
            message_lines.append('🏥 مدارک پزشکی: ✅ ارسال شده')
        
        # Add description if exists
        if data.get('description'):
            message_lines.append(f'📝 توضیحات: {data.get("description")}')
        
        message_lines.extend([
            '',
            '✅ آیا اطلاعات صحیح است؟',
        ])
        
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[
                self._button('confirm_leave', '✅ تایید و ثبت'),
                self._button('cancel_leave', '❌ انصراف')
            ])
        ])
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _handle_leave_confirmation(self, chat_id: str, user: RubikaUser, button_id: str) -> None:
        """پردازش تایید نهایی درخواست مرخصی"""
        if button_id == 'confirm_leave':
            await self._save_leave_request(chat_id, user)
        else:
            await self._cancel_leave_request(chat_id, user)
    
    async def _save_leave_request(self, chat_id: str, user: RubikaUser) -> None:
        """ذخیره درخواست مرخصی در دیتابیس"""
        @_sync_db
        def save_leave():
            from rubika_bot.models import LeaveRequestState
            from leave_reports.models import ShiftReport
            from accounts.models import UserProfile
            from django.contrib.auth.models import User
            from django.core.exceptions import ValidationError
            from datetime import datetime
            from django.utils import timezone
            from datetime import timedelta
            import jdatetime
            
            try:
                state = LeaveRequestState.objects.select_related('rubika_user', 'rubika_user__user').get(rubika_user=user)
                data = state.data

                # دکمه تایید ممکن است روی پیام قدیمی/تکراری زده شود؛ در این حالت
                # state قبلاً reset شده و داده‌ها خالی هستند.
                if not data.get('date') or not data.get('leave_type'):
                    state.reset()
                    return False, 'این درخواست منقضی شده یا قبلاً ثبت شده است. لطفاً از ابتدا درخواست جدیدی ثبت کنید.'

                # بررسی اجباری بودن عکس برگ استعلاجی برای مرخصی استعلاجی
                if data.get('leave_type') == 'sick_leave':
                    import os
                    med_rel_path = data.get('medical_document_path')
                    med_abs_path = os.path.join(settings.MEDIA_ROOT, med_rel_path) if med_rel_path else None
                    if not med_rel_path or not med_abs_path or not os.path.exists(med_abs_path):
                        return False, 'برای مرخصی استعلاجی، ارسال عکس برگ استعلاجی الزامی است.'

                # بررسی تاریخ قبل از ایجاد درخواست (بررسی مجدد برای اطمینان)
                try:
                    shift_date = datetime.fromisoformat(data['date']).date()
                except (TypeError, ValueError):
                    state.reset()
                    return False, 'تاریخ درخواست نامعتبر است. لطفاً از ابتدا درخواست جدیدی ثبت کنید.'

                from leave_reports.registration_window import validate_submission_date
                submission_error = validate_submission_date(shift_date)
                if submission_error:
                    return False, f'⚠️ {submission_error}'
                
                # Get user profile (optimized with select_related)
                profile = UserProfile.objects.select_related('position', 'section', 'user').get(user=user.user)
                
                # Create leave request
                leave_request = ShiftReport()
                leave_request.user = user.user
                leave_request.leave_type = data['leave_type']
                leave_request.shift_date = shift_date
                leave_request.shift_type = data['shift_type']
                leave_request.work_group = profile.group or 'نامشخص'
                leave_request.crate_by = profile
                
                # Add optional fields
                if data.get('description'):
                    leave_request.description = data['description']
                
                if data.get('replacement_id'):
                    leave_request.replacement_person = User.objects.get(id=data['replacement_id'])
                
                if data.get('start_time'):
                    from datetime import time as dt_time
                    leave_request.start_time = dt_time.fromisoformat(data['start_time'])
                if data.get('end_time'):
                    from datetime import time as dt_time
                    leave_request.end_time = dt_time.fromisoformat(data['end_time'])
                if data.get('leave_hours'):
                    leave_request.leave_hours = data['leave_hours']
                
                # Add medical document if exists
                if data.get('medical_document_path'):
                    from django.core.files import File
                    import os
                    file_path = os.path.join(settings.MEDIA_ROOT, data['medical_document_path'])
                    if os.path.exists(file_path):
                        with open(file_path, 'rb') as f:
                            file_name = os.path.basename(data['medical_document_path'])
                            leave_request.medical_document.save(file_name, File(f), save=False)

                if leave_request.leave_type == 'sick_leave' and not leave_request.medical_document:
                    return False, 'برای مرخصی استعلاجی، ارسال عکس برگ استعلاجی الزامی است.'

                # Set status
                if leave_request.leave_type in ['absence', 'sick_leave', 'hourly']:
                    leave_request.status = 'pending_approval'
                    leave_request.replacement_approved = True
                else:
                    leave_request.status = 'pending_replacement'
                
                leave_request.save()
                
                # Reset state
                state.reset()
                
                return True, leave_request.id

            except ValidationError as exc:
                message = '، '.join(exc.messages) if exc.messages else str(exc)
                logger.warning('Leave request rejected by validation: %s', message)
                return False, message

            except Exception as e:
                logger.exception(f"Error saving leave request: {e}")
                return False, str(e)
        
        success, result = await save_leave()
        
        if success:
            message = f'✅ درخواست مرخصی شما با موفقیت ثبت شد!\n\n🎫 شماره درخواست: {result}\n\n📱 می‌توانید وضعیت درخواست خود را از پنل وب سایت پیگیری کنید.'
            keyboard = self._build_command_keyboard(connected=True)
            await self._send_text_message(chat_id, message, keyboard)
        else:
            message = f'❌ خطا در ثبت درخواست:\n{result}\n\nلطفاً دوباره تلاش کنید یا با پشتیبانی تماس بگیرید.'
            await self._send_text_message(chat_id, message)

    async def _handle_leave_approval_action(self, chat_id: str, user: RubikaUser, button_id: str) -> None:
        """
        پردازش کلیک روی دکمه‌های تایید یا رد درخواست مرخصی
        فرمت button_id: approve_leave_replacement_123 یا reject_leave_manager_456
        """
        # بررسی اتصال کاربر
        if not user.user:
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
            ])
            await self._send_text_message(
                chat_id, 
                '⚠️ برای انجام این عملیات، ابتدا باید به حساب کاربری خود متصل شوید.',
                keyboard
            )
            return
        
        # Parse button_id
        parts = button_id.split('_')
        if len(parts) < 4:
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
            ])
            await self._send_text_message(chat_id, '❌ فرمت دکمه نامعتبر است.', keyboard)
            return
        
        action = parts[0]  # approve or reject
        # parts[1] is 'leave'
        approval_type = parts[2]  # replacement or manager
        # تبدیل اعداد فارسی و عربی به انگلیسی در leave_id
        leave_id = normalize_digits(parts[3])  # درخواست ID
        
        # دریافت اطلاعات درخواست مرخصی
        @_sync_db
        def get_leave_info():
            from leave_reports.models import ShiftReport
            from datetime import timedelta
            import jdatetime
            
            try:
                leave = ShiftReport.objects.select_related(
                    'user', 'replacement_person', 'final_approver'
                ).get(id=leave_id)
                
                # بررسی دسترسی
                if approval_type == 'replacement':
                    if leave.replacement_person != user.user:
                        return None, 'access_denied'
                    if leave.status != 'pending_replacement':
                        return None, 'invalid_status'
                elif approval_type == 'manager':
                    if not leave.can_be_approved_by(user.user):
                        return None, 'access_denied'
                    if leave.status != 'pending_approval':
                        return None, 'invalid_status'
                else:
                    return None, 'invalid_type'
                
                # بررسی مهلت 3 روزه برای تأیید
                today = timezone.now().date()
                max_allowed_date = leave.shift_date + timedelta(days=3)
                if today > max_allowed_date:
                    jalali_shift_date = jdatetime.date.fromgregorian(date=leave.shift_date)
                    jalali_max_date = jdatetime.date.fromgregorian(date=max_allowed_date)
                    return None, f'expired|{jalali_shift_date.strftime("%Y/%m/%d")}|{jalali_max_date.strftime("%Y/%m/%d")}'
                
                return leave, 'ok'
                
            except ShiftReport.DoesNotExist:
                return None, 'not_found'
        
        leave_request, status = await get_leave_info()
        
        # بررسی خطاها
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
        ])
        
        if status == 'not_found':
            await self._send_text_message(chat_id, '❌ درخواست مرخصی یافت نشد.', keyboard)
            return
        elif status == 'access_denied':
            await self._send_text_message(chat_id, '⚠️ شما مجاز به انجام این عملیات نیستید.', keyboard)
            return
        elif status == 'invalid_status':
            await self._send_text_message(chat_id, '⚠️ این درخواست قابل پردازش نیست (احتمالاً قبلاً پردازش شده است).', keyboard)
            return
        elif status.startswith('expired|'):
            # استخراج اطلاعات تاریخ از status
            parts = status.split('|')
            if len(parts) >= 3:
                shift_date_str = parts[1]
                max_date_str = parts[2]
                message = f'⏰ مهلت تأیید این درخواست به پایان رسیده است.\n\n📅 تاریخ مرخصی: {shift_date_str}\n⏳ آخرین مهلت تأیید: {max_date_str}'
            else:
                message = '⏰ مهلت تأیید این درخواست به پایان رسیده است.'
            await self._send_text_message(chat_id, message, keyboard)
            return
        elif status != 'ok':
            await self._send_text_message(chat_id, '❌ خطای نامشخص در بررسی دسترسی.', keyboard)
            return
        
        # اگر رد باشد، درخواست دلیل رد
        if action == 'reject':
            await self._ask_rejection_reason(chat_id, user, leave_id, approval_type)
            return
        
        # اگر تایید باشد، پردازش تایید
        if action == 'approve':
            await self._process_leave_approval(chat_id, user, leave_request, approval_type)
    
    async def _ask_rejection_reason(self, chat_id: str, user: RubikaUser, leave_id: str, approval_type: str) -> None:
        """درخواست دلیل رد از کاربر"""
        # ذخیره state برای پردازش پاسخ بعدی
        @_sync_db
        def save_rejection_state():
            from rubika_bot.models import LeaveRequestState
            state, _ = LeaveRequestState.objects.get_or_create(rubika_user=user)
            state.step = 'rejection_reason'
            state.data = {
                'leave_id': leave_id,
                'approval_type': approval_type
            }
            state.save()
        
        await save_rejection_state()
        
        message_lines = [
            '📝 دلیل رد درخواست',
            '',
            'لطفاً دلیل رد این درخواست را وارد کنید:',
            '',
            '(این دلیل به درخواست‌دهنده نمایش داده می‌شود)',
        ]
        
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('cancel_rejection', '❌ انصراف')])
        ])
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _process_leave_approval(self, chat_id: str, user: RubikaUser, leave_request, approval_type: str) -> None:
        """پردازش تایید درخواست مرخصی"""
        @_sync_db
        def approve_leave():
            from django.utils import timezone
            from datetime import timedelta
            import jdatetime
            from leave_reports.utils import (
                send_notification_to_requester_approved
            )
            from rubika_bot.models import WebhookLog
            
            try:
                # بررسی مهلت 3 روزه برای تأیید (بررسی مجدد برای اطمینان)
                today = timezone.now().date()
                max_allowed_date = leave_request.shift_date + timedelta(days=3)
                if today > max_allowed_date:
                    jalali_shift_date = jdatetime.date.fromgregorian(date=leave_request.shift_date)
                    jalali_max_date = jdatetime.date.fromgregorian(date=max_allowed_date)
                    return False, f'⏰ مهلت تأیید این درخواست به پایان رسیده است.\n\n📅 تاریخ مرخصی: {jalali_shift_date.strftime("%Y/%m/%d")}\n⏳ آخرین مهلت تأیید: {jalali_max_date.strftime("%Y/%m/%d")}'
                
                requester_name = leave_request.user.get_full_name() or leave_request.user.username
                leave_type = leave_request.get_leave_type_display()
                
                if approval_type == 'replacement':
                    # تایید توسط جایگزین
                    leave_request.replacement_approved = True
                    leave_request.replacement_approved_at = timezone.now()
                    leave_request.status = 'pending_approval'
                    leave_request.save()
                    
                    # ثبت لاگ
                    WebhookLog.log_outgoing(
                        title='تایید جایگزینی مرخصی',
                        message=f'{user.user.get_full_name()} درخواست {leave_type} {requester_name} را تایید کرد',
                        data={
                            'leave_id': leave_request.id,
                            'approver': user.user.username,
                            'approval_type': 'replacement',
                            'chat_id': chat_id
                        }
                    )
                    
                    # نوتیفیکیشن مدیر توسط سیگنال post_save ارسال می‌شود
                    # (وقتی status از pending_replacement به pending_approval تغییر می‌کند)
                    # فقط نوتیفیکیشن درخواست‌دهنده ارسال می‌شود
                    send_notification_to_requester_approved(leave_request, approved_by_type='replacement')
                    
                    return True, 'تأیید جایگزینی با موفقیت انجام شد. درخواست برای تأیید نهایی مدیر ارسال شد.'
                    
                elif approval_type == 'manager':
                    # تایید نهایی توسط مدیر
                    leave_request.status = 'approved'
                    leave_request.final_approver = user.user.userprofile
                    leave_request.final_approved_at = timezone.now()
                    leave_request.registration = True
                    leave_request.save()
                    
                    # ثبت لاگ
                    WebhookLog.log_outgoing(
                        title='تایید نهایی مرخصی',
                        message=f'{user.user.get_full_name()} درخواست {leave_type} {requester_name} را تایید نهایی کرد',
                        data={
                            'leave_id': leave_request.id,
                            'approver': user.user.username,
                            'approval_type': 'manager',
                            'chat_id': chat_id
                        }
                    )
                    
                    # ارسال نوتیفیکیشن به درخواست‌دهنده
                    send_notification_to_requester_approved(leave_request, approved_by_type='manager')
                    
                    return True, 'درخواست با موفقیت تأیید شد و به درخواست‌دهنده اطلاع داده شد.'
                
                return False, 'نوع تایید نامعتبر است.'
                
            except Exception as e:
                logger.exception(f"Error approving leave: {e}")
                return False, f'خطا در تایید: {str(e)}'
        
        success, message = await approve_leave()
        
        if success:
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
            ])
            await self._send_text_message(chat_id, f'✅ {message}', keyboard)
        else:
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
            ])
            await self._send_text_message(chat_id, f'❌ {message}', keyboard)
    
    async def _process_rejection_reason(self, chat_id: str, user: RubikaUser, text: str, leave_state) -> None:
        """پردازش دلیل رد درخواست مرخصی"""
        rejection_reason = text.strip()
        
        if not rejection_reason:
            await self._send_text_message(chat_id, '⚠️ لطفاً دلیل رد را وارد کنید یا از دکمه انصراف استفاده کنید.')
            return
        
        # دریافت اطلاعات از state
        leave_id = leave_state.data.get('leave_id')
        approval_type = leave_state.data.get('approval_type')
        
        if not leave_id or not approval_type:
            await self._send_text_message(chat_id, '❌ خطا در دریافت اطلاعات درخواست.')
            # Reset state
            @_sync_db
            def reset():
                leave_state.reset()
            await reset()
            return
        
        # پردازش رد درخواست
        @_sync_db
        def reject_leave():
            from leave_reports.models import ShiftReport
            from django.utils import timezone
            from datetime import timedelta
            import jdatetime
            from leave_reports.utils import send_notification_to_requester_rejected
            from rubika_bot.models import WebhookLog
            
            try:
                leave_request = ShiftReport.objects.select_related(
                    'user', 'replacement_person'
                ).get(id=leave_id)
                
                # بررسی دسترسی
                if approval_type == 'replacement':
                    if leave_request.replacement_person != user.user:
                        return False, 'access_denied'
                    if leave_request.status != 'pending_replacement':
                        return False, 'invalid_status'
                elif approval_type == 'manager':
                    if not leave_request.can_be_approved_by(user.user):
                        return False, 'access_denied'
                    if leave_request.status != 'pending_approval':
                        return False, 'invalid_status'
                else:
                    return False, 'invalid_type'
                
                # بررسی مهلت 3 روزه برای رد (همان محدودیت تأیید)
                today = timezone.now().date()
                max_allowed_date = leave_request.shift_date + timedelta(days=3)
                if today > max_allowed_date:
                    jalali_shift_date = jdatetime.date.fromgregorian(date=leave_request.shift_date)
                    jalali_max_date = jdatetime.date.fromgregorian(date=max_allowed_date)
                    return False, f'expired|{jalali_shift_date.strftime("%Y/%m/%d")}|{jalali_max_date.strftime("%Y/%m/%d")}'
                
                requester_name = leave_request.user.get_full_name() or leave_request.user.username
                leave_type = leave_request.get_leave_type_display()
                
                # رد درخواست
                leave_request.status = 'rejected'
                leave_request.rejection_reason = rejection_reason
                leave_request.rejected_by = user.user
                leave_request.rejected_at = timezone.now()
                leave_request.save()
                
                # ثبت لاگ
                WebhookLog.log_outgoing(
                    title=f'رد درخواست مرخصی ({approval_type})',
                    message=f'{user.user.get_full_name()} درخواست {leave_type} {requester_name} را رد کرد. دلیل: {rejection_reason}',
                    data={
                        'leave_id': leave_id,
                        'rejector': user.user.username,
                        'rejection_type': approval_type,
                        'rejection_reason': rejection_reason,
                        'chat_id': chat_id
                    }
                )
                
                # ارسال نوتیفیکیشن به درخواست‌دهنده
                send_notification_to_requester_rejected(leave_request, rejected_by_type=approval_type)
                
                # Reset state
                leave_state.reset()
                
                return True, 'درخواست با موفقیت رد شد و به درخواست‌دهنده اطلاع داده شد.'
                
            except ShiftReport.DoesNotExist:
                return False, 'not_found'
            except Exception as e:
                logger.exception(f"Error rejecting leave: {e}")
                return False, f'خطا: {str(e)}'
        
        success, message = await reject_leave()
        
        if success:
            await self._send_text_message(chat_id, f'✅ {message}')
        elif message == 'access_denied':
            await self._send_text_message(chat_id, '⚠️ شما مجاز به انجام این عملیات نیستید.')
        elif message == 'invalid_status':
            await self._send_text_message(chat_id, '⚠️ این درخواست قابل رد نیست (احتمالاً قبلاً پردازش شده است).')
        elif message == 'not_found':
            await self._send_text_message(chat_id, '❌ درخواست مرخصی یافت نشد.')
        elif message.startswith('expired|'):
            # استخراج اطلاعات تاریخ از message
            parts = message.split('|')
            if len(parts) >= 3:
                shift_date_str = parts[1]
                max_date_str = parts[2]
                error_message = f'⏰ مهلت رد این درخواست به پایان رسیده است.\n\n📅 تاریخ مرخصی: {shift_date_str}\n⏳ آخرین مهلت: {max_date_str}'
            else:
                error_message = '⏰ مهلت رد این درخواست به پایان رسیده است.'
            await self._send_text_message(chat_id, error_message)
        else:
            await self._send_text_message(chat_id, f'❌ {message}')

    # ============= Gym referral handlers =============

    async def _start_gym_referral(self, chat_id: str, user: RubikaUser) -> None:
        if not user.user_id:
            await self._send_text_message(
                chat_id,
                '⚠️ برای استفاده از معرفی‌نامه باشگاه ابتدا حساب روبیکای خود را متصل کنید.',
                self._build_command_keyboard(connected=False),
            )
            return

        @sync_to_async(thread_sensitive=True)
        def initialize_state():
            from .models import GymReferralState
            state = GymReferralState.get_or_create_for_user(user)
            state.reset()
            state.update_step('select_beneficiary', {'operation_id': uuid.uuid4().hex})

        await initialize_state()
        await self._show_gym_beneficiaries(chat_id, user)

    async def _show_gym_beneficiaries(self, chat_id: str, user: RubikaUser) -> None:
        if not user.user_id:
            await self._start_gym_referral(chat_id, user)
            return
        from gym_referrals.rubika import RubikaReferralAdapter
        try:
            beneficiaries = await RubikaReferralAdapter.beneficiaries(user)
        except Exception:
            logger.exception('Unable to load gym referral beneficiaries for chat %s', chat_id)
            await self._send_text_message(chat_id, '❌ اطلاعات پرسنلی شما قابل دریافت نیست.', self._build_command_keyboard(True))
            return

        @sync_to_async(thread_sensitive=True)
        def set_step():
            from .models import GymReferralState
            state = GymReferralState.get_or_create_for_user(user)
            expired = state.updated_at < timezone.now() - timezone.timedelta(minutes=30)
            if state.step == 'idle' or expired:
                state.data = {'operation_id': uuid.uuid4().hex}
            state.update_step('select_beneficiary')

        await set_step()
        rows = []
        for item in beneficiaries:
            label = '👤 خودم' if item['type'] == 'EMPLOYEE' else f"👤 {item['relation']} - {item['name']}"
            rows.append(KeypadRow(buttons=[self._button(
                f"gym_beneficiary_{item['type']}_{item['id']}", label
            )]))
        rows.append(KeypadRow(buttons=[self._button('gym_referral_cancel', '❌ انصراف')]))
        await self._send_text_message(chat_id, 'فرد مورد نظر برای معرفی به باشگاه را انتخاب کنید:', Keypad(rows=rows))

    async def _select_gym_beneficiary(self, chat_id: str, user: RubikaUser, button_id: str) -> None:
        from gym_referrals.rubika import RubikaReferralAdapter
        try:
            payload = button_id[len('gym_beneficiary_'):]
            beneficiary_type, beneficiary_id = payload.rsplit('_', 1)
            beneficiary_id = int(beneficiary_id)
        except (ValueError, TypeError):
            await self._gym_referral_error(chat_id, 'INVALID_INPUT')
            return

        @sync_to_async(thread_sensitive=True)
        def valid_state():
            from .models import GymReferralState
            state = GymReferralState.objects.filter(
                rubika_user=user, step='select_beneficiary',
                updated_at__gte=timezone.now() - timezone.timedelta(minutes=30),
            ).first()
            return bool(state)

        if not await valid_state():
            await self._gym_referral_error(chat_id, 'INVALID_STATE')
            return
        try:
            beneficiaries = await RubikaReferralAdapter.beneficiaries(user)
            selected = next(item for item in beneficiaries if item['type'] == beneficiary_type and item['id'] == beneficiary_id)
            active = await RubikaReferralAdapter.active(user, beneficiary_type, beneficiary_id)
        except (PermissionError, StopIteration):
            await self._gym_referral_error(chat_id, 'UNAUTHORIZED_BENEFICIARY')
            return
        except Exception:
            logger.exception('Beneficiary selection failed for chat %s', chat_id)
            await self._gym_referral_error(chat_id, 'BENEFICIARY_NOT_ELIGIBLE')
            return

        if active:
            @sync_to_async(thread_sensitive=True)
            def save_active_state():
                from .models import GymReferralState
                state = GymReferralState.objects.get(rubika_user=user)
                state.update_step('active_referral', {'referral_number': active.referral_number})
            await save_active_state()
            await self._send_text_message(chat_id, self._format_active_referral(active), Keypad(rows=[
                KeypadRow(buttons=[self._button(f'gym_cancel_ask_{active.referral_number}', 'لغو معرفی‌نامه')]),
                KeypadRow(buttons=[self._button('gym_referrals', '🔙 انتخاب فرد دیگر')]),
                KeypadRow(buttons=[self._button('start', '🏠 منوی اصلی')]),
            ]))
            return

        @sync_to_async(thread_sensitive=True)
        def save_beneficiary():
            from .models import GymReferralState
            state = GymReferralState.objects.get(rubika_user=user)
            state.update_step('select_gym', {
                'beneficiary_type': beneficiary_type, 'beneficiary_id': beneficiary_id,
                'beneficiary_name': selected['name'],
            })
        await save_beneficiary()
        await self._show_gym_choices(chat_id, user, 1)

    async def _show_gym_choices(self, chat_id: str, user: RubikaUser, page: int = 1) -> None:
        from gym_referrals.rubika import RubikaReferralAdapter
        @sync_to_async(thread_sensitive=True)
        def valid_state():
            from .models import GymReferralState
            return GymReferralState.objects.filter(
                rubika_user=user, step='select_gym',
                updated_at__gte=timezone.now() - timezone.timedelta(minutes=30),
            ).exists()
        if not await valid_state():
            await self._gym_referral_error(chat_id, 'INVALID_STATE')
            return
        gyms = await RubikaReferralAdapter.gyms()
        page_size = 6
        total_pages = max(1, (len(gyms) + page_size - 1) // page_size)
        page = max(1, min(page, total_pages))
        visible = gyms[(page - 1) * page_size:page * page_size]
        if not visible:
            await self._send_text_message(chat_id, 'در حال حاضر باشگاه دارای قرارداد معتبر وجود ندارد.', Keypad(rows=[
                KeypadRow(buttons=[self._button('gym_referral_back_beneficiaries', '🔙 بازگشت')]),
            ]))
            return
        rows = [KeypadRow(buttons=[self._button(f"gym_select_{gym['id']}", f"🏋️ {gym['name']}")]) for gym in visible]
        navigation = []
        if page > 1:
            navigation.append(self._button(f'gym_page_{page - 1}', 'قبلی'))
        if page < total_pages:
            navigation.append(self._button(f'gym_page_{page + 1}', 'بعدی'))
        if navigation:
            rows.append(KeypadRow(buttons=navigation))
        rows.extend([
            KeypadRow(buttons=[self._button('gym_referral_back_beneficiaries', '🔙 بازگشت')]),
            KeypadRow(buttons=[self._button('gym_referral_cancel', '❌ انصراف')]),
        ])
        await self._send_text_message(chat_id, 'باشگاه مورد نظر را انتخاب کنید:', Keypad(rows=rows))

    async def _select_gym(self, chat_id: str, user: RubikaUser, button_id: str) -> None:
        from gym_referrals.rubika import RubikaReferralAdapter
        try:
            gym_id = int(button_id[len('gym_select_'):])
        except ValueError:
            await self._gym_referral_error(chat_id, 'INVALID_INPUT')
            return

        @sync_to_async(thread_sensitive=True)
        def load_state():
            from .models import GymReferralState
            return GymReferralState.objects.filter(
                rubika_user=user, step='select_gym',
                updated_at__gte=timezone.now() - timezone.timedelta(minutes=30),
            ).first()
        state = await load_state()
        if not state:
            await self._gym_referral_error(chat_id, 'INVALID_STATE')
            return
        gym = await RubikaReferralAdapter.gym(gym_id)
        if not gym:
            await self._gym_referral_error(chat_id, 'GYM_NOT_ACTIVE')
            return

        @sync_to_async(thread_sensitive=True)
        def load_beneficiary_gender():
            from accounts.models import Dependent, UserProfile
            from gym_referrals.models import Referral
            try:
                if state.data.get('beneficiary_type') == Referral.BeneficiaryType.EMPLOYEE:
                    return UserProfile.objects.get(pk=state.data['beneficiary_id']).gender
                return Dependent.objects.get(pk=state.data['beneficiary_id']).gender
            except (UserProfile.DoesNotExist, Dependent.DoesNotExist, KeyError, TypeError, ValueError):
                return ''
        if not gym.allows_gender(await load_beneficiary_gender()):
            from gym_referrals.services import _gender_restriction_message
            await self._gym_referral_error(chat_id, 'GENDER_RESTRICTED', text=_gender_restriction_message(gym))
            return

        @sync_to_async(thread_sensitive=True)
        def save_gym():
            from .models import GymReferralState
            current = GymReferralState.objects.get(rubika_user=user)
            current.update_step('confirm', {'gym_id': gym.pk, 'gym_name': gym.name})
            return current.data
        data = await save_gym()
        message = f"لطفاً اطلاعات را بررسی کنید:\n\n👤 فرد:\n{data['beneficiary_name']}\n\n🏋️ باشگاه:\n{gym.name}\n\nآیا معرفی‌نامه صادر شود؟"
        await self._send_text_message(chat_id, message, Keypad(rows=[
            KeypadRow(buttons=[self._button('gym_referral_confirm', '✅ تأیید'), self._button('gym_referral_cancel', '❌ انصراف')]),
            KeypadRow(buttons=[self._button('gym_referral_back_beneficiaries', '🔙 بازگشت')]),
        ]))

    async def _confirm_gym_referral(self, chat_id: str, user: RubikaUser) -> None:
        from gym_referrals.rubika import RubikaReferralAdapter
        from gym_referrals.services import ReferralError

        @sync_to_async(thread_sensitive=True)
        def load_confirmation():
            from .models import GymReferralState
            state = GymReferralState.objects.filter(
                rubika_user=user, step='confirm',
                updated_at__gte=timezone.now() - timezone.timedelta(minutes=30),
            ).first()
            return dict(state.data) if state else None
        data = await load_confirmation()
        if not data:
            await self._gym_referral_error(chat_id, 'INVALID_STATE')
            return
        try:
            referral, _ = await RubikaReferralAdapter.create(
                user, data['beneficiary_type'], data['beneficiary_id'], data['gym_id'],
                f"rubika-gym:{user.chat_id}:{data['operation_id']}",
            )
        except ReferralError as exc:
            await self._gym_referral_error(chat_id, exc.code, exc.existing_referral)
            return
        except (KeyError, PermissionError):
            await self._gym_referral_error(chat_id, 'UNAUTHORIZED_BENEFICIARY')
            return
        except Exception:
            logger.exception('Gym referral creation failed for chat %s', chat_id)
            await self._gym_referral_error(chat_id, 'UNKNOWN_ERROR')
            return

        @sync_to_async(thread_sensitive=True)
        def reset_state():
            from .models import GymReferralState
            GymReferralState.objects.get(rubika_user=user).reset()
        await reset_state()
        base_url = getattr(settings, 'PUBLIC_BASE_URL', 'https://miepcoj.ir').rstrip('/')
        from gym_referrals.presentation import format_jalali
        verify_url = f"{base_url}/gym-referrals/api/referrals/verify/{referral.public_token}/"
        message = (
            f"✅ معرفی‌نامه با موفقیت صادر شد.\n\n👤 فرد:\n{referral.beneficiary_full_name_snapshot}"
            f"\n\n🏋️ باشگاه:\n{referral.gym.name}\n\n🔢 شماره معرفی:\n{referral.referral_number}"
            f"\n\n📅 تاریخ صدور: {format_jalali(referral.issue_date)}\n📅 اعتبار تا: {format_jalali(referral.valid_until)}"
            f"\n\n🔗 استعلام امن:\n{verify_url}"
        )
        await self._send_text_message(chat_id, message, self._build_command_keyboard(True))

    async def _cancel_gym_referral(self, chat_id: str, user: RubikaUser) -> None:
        @sync_to_async(thread_sensitive=True)
        def reset_state():
            from .models import GymReferralState
            state = GymReferralState.objects.filter(rubika_user=user).first()
            if state:
                state.reset()
        await reset_state()
        await self._send_text_message(chat_id, 'فرآیند معرفی به باشگاه لغو شد.', self._build_command_keyboard(bool(user.user_id)))

    async def _ask_cancel_gym_referral(self, chat_id: str, user: RubikaUser, referral_number: str) -> None:
        @sync_to_async(thread_sensitive=True)
        def validate_and_store():
            from .models import GymReferralState
            from gym_referrals.models import Referral
            referral = Referral.objects.filter(referral_number=referral_number, employee=user.user, status=Referral.Status.ACTIVE).first()
            if not referral:
                return False
            state = GymReferralState.get_or_create_for_user(user)
            state.update_step('cancel_confirm', {'referral_number': referral.referral_number})
            return True
        if not user.user_id or not await validate_and_store():
            await self._gym_referral_error(chat_id, 'UNAUTHORIZED_BENEFICIARY')
            return
        await self._send_text_message(chat_id, 'آیا از لغو این معرفی‌نامه مطمئن هستید؟', Keypad(rows=[
            KeypadRow(buttons=[self._button('gym_cancel_confirm', '✅ بله، لغو شود'), self._button('gym_referral_cancel', '❌ خیر')]),
        ]))

    async def _confirm_cancel_gym_referral(self, chat_id: str, user: RubikaUser) -> None:
        from gym_referrals.rubika import RubikaReferralAdapter
        from gym_referrals.services import ReferralError
        @sync_to_async(thread_sensitive=True)
        def load_number():
            from .models import GymReferralState
            state = GymReferralState.objects.filter(rubika_user=user, step='cancel_confirm').first()
            return state.data.get('referral_number') if state else None
        number = await load_number()
        if not number:
            await self._gym_referral_error(chat_id, 'INVALID_STATE')
            return
        try:
            await RubikaReferralAdapter.cancel(user, number)
        except PermissionError:
            await self._gym_referral_error(chat_id, 'UNAUTHORIZED_BENEFICIARY')
            return
        except ReferralError as exc:
            await self._gym_referral_error(chat_id, exc.code)
            return
        await self._cancel_gym_referral(chat_id, user)
        await self._send_text_message(chat_id, '✅ معرفی‌نامه با موفقیت لغو شد.', self._build_command_keyboard(True))

    async def _gym_referral_error(self, chat_id: str, code: str, existing=None, text: str = '') -> None:
        messages = {
            'ACTIVE_REFERRAL_ALREADY_EXISTS': 'این فرد در حال حاضر معرفی‌نامه فعال دارد و تا پایان یا لغو آن امکان دریافت معرفی‌نامه جدید وجود ندارد.',
            'BENEFICIARY_NOT_ELIGIBLE': 'این فرد در حال حاضر شرایط دریافت معرفی‌نامه را ندارد.',
            'UNAUTHORIZED_BENEFICIARY': 'دسترسی به فرد انتخاب‌شده مجاز نیست.',
            'FORBIDDEN': 'دسترسی به فرد انتخاب‌شده مجاز نیست.',
            'GYM_NOT_ACTIVE': 'باشگاه انتخاب‌شده فعال نیست.',
            'GYM_CONTRACT_EXPIRED': 'قرارداد باشگاه انتخاب‌شده معتبر نیست.',
            'GENDER_RESTRICTED': 'جنسیت فرد انتخاب‌شده با نوع باشگاه (مردانه یا زنانه) سازگار نیست.',
            'REFERRAL_EXPIRED': 'اعتبار معرفی‌نامه پایان یافته است.',
            'REFERRAL_CANCELLED': 'معرفی‌نامه لغو شده است.',
            'REFERRAL_ALREADY_USED': 'معرفی‌نامه قبلاً استفاده شده است.',
            'INVALID_STATE': 'این عملیات منقضی یا قبلاً پردازش شده است. لطفاً دوباره از منوی معرفی به باشگاه شروع کنید.',
            'INVALID_INPUT': 'اطلاعات ارسالی معتبر نیست.',
            'UNKNOWN_ERROR': 'صدور معرفی‌نامه انجام نشد. لطفاً دوباره تلاش کنید.',
        }
        message = f"❌ {text or messages.get(code, 'انجام عملیات ممکن نیست.')}"
        if existing:
            message += f"\n\n🏋️ باشگاه: {existing.gym.name}\n🔢 شماره معرفی: {existing.referral_number}\n📅 اعتبار تا: {existing.valid_until}"
        await self._send_text_message(chat_id, message, Keypad(rows=[
            KeypadRow(buttons=[self._button('gym_referrals', '🔄 شروع مجدد'), self._button('start', '🏠 منوی اصلی')]),
        ]))

    @staticmethod
    def _format_active_referral(referral) -> str:
        from gym_referrals.presentation import format_jalali
        source = '\nنوع معرفی‌نامه: معرفی‌نامه فیزیکی قبلی' if referral.source == 'PHYSICAL_LEGACY' else ''
        return (
            f"✅ این فرد در حال حاضر معرفی‌نامه فعال دارد.\n\n👤 فرد:\n{referral.beneficiary_full_name_snapshot}"
            f"\n\n🏋️ باشگاه:\n{referral.gym.name}\n\n🔢 شماره معرفی:\n{referral.referral_number}"
            f"\n\n📅 اعتبار تا: {format_jalali(referral.valid_until)}{source}"
        )

    _EMPLOYEE_ONLY_BUTTONS = {
        'payslip', 'leave_request', 'voice_leave', 'voice_confirm_leave', 'voice_edit_leave',
        'leave_inbox', 'my_leaves', 'cancel_leave', 'cancel_rejection',
        'gym_referrals', 'gym_referral_cancel', 'gym_referral_back_beneficiaries',
        'gym_referral_confirm', 'gym_cancel_confirm', 'my_dependents',
    }
    _EMPLOYEE_ONLY_PREFIXES = (
        'payslip_', 'leavetype_', 'shifttype_', 'replacement_', 'approve_leave_',
        'reject_leave_', 'gym_beneficiary_', 'gym_select_', 'gym_page_', 'gym_cancel_ask_',
    )

    def _is_employee_only_button(self, button_id: str) -> bool:
        return (
            button_id in self._EMPLOYEE_ONLY_BUTTONS
            or button_id.startswith(self._EMPLOYEE_ONLY_PREFIXES)
        )

    async def _is_gym_operator(self, user) -> bool:
        @_sync_db
        def check() -> bool:
            from gym_referrals.models import GymOperator
            if not user or not user.user_id:
                return False
            return GymOperator.objects.filter(
                user=user.user, is_active=True, gym__is_active=True,
            ).exists()
        return await check()

    async def _send_personnel_restricted(self, chat_id: str) -> None:
        message = (
            '⚠️ این بخش مخصوص پرسنل است و برای حساب اپراتور باشگاه فعال نیست.\n\n'
            'از منوی «باشگاه من» می‌توانید معرفی‌نامه‌ها و مراجعات را مدیریت کنید:'
        )
        buttons = Keypad(rows=[
            KeypadRow(buttons=[self._button('my_gym', '🏢 باشگاه من'), self._button('start', '🏠 منوی اصلی')]),
        ])
        await self._send_text_message(chat_id, message, buttons)

    # ============= Gym Operator Panel =============

    async def _start_gym_operator_panel(self, chat_id: str, user: RubikaUser) -> None:
        from gym_referrals.rubika import RubikaGymOperatorAdapter
        if not user.user_id:
            message = '⚠️ برای دسترسی به پنل باشگاه، ابتدا باید به حساب کاربری خود متصل شوید.\n\n🔗 از دکمه‌های زیر برای اتصال استفاده کنید:'
            await self._send_text_message(chat_id, message, self._build_command_keyboard(False))
            return
        try:
            gyms = await RubikaGymOperatorAdapter.operator_gyms(user)
        except PermissionError:
            await self._send_personnel_restricted(chat_id)
            return
        if not gyms:
            await self._send_text_message(chat_id, '⚠️ برای شما هیچ باشگاهی ثبت نشده است.', self._build_command_keyboard(True, operator=True))
            return
        if len(gyms) == 1:
            await self._show_gym_operator_panel(chat_id, user, gyms[0]['id'])
            return
        rows = [KeypadRow(buttons=[self._button(f'op_selgym_{gym["id"]}', f'🏢 {gym["name"]}')]) for gym in gyms]
        rows.append(KeypadRow(buttons=[self._button('start', '🏠 منوی اصلی')]))
        await self._send_text_message(chat_id, 'باشگاه مورد نظر را انتخاب کنید:', Keypad(rows=rows))

    async def _open_operator_gym(self, chat_id: str, user: RubikaUser, raw_gym_id: str) -> None:
        try:
            gym_id = int(raw_gym_id)
        except (TypeError, ValueError):
            await self._operator_error(chat_id, 'INVALID_INPUT')
            return
        await self._show_gym_operator_panel(chat_id, user, gym_id)

    async def _show_gym_operator_panel(self, chat_id: str, user: RubikaUser, gym_id) -> None:
        from gym_referrals.rubika import RubikaGymOperatorAdapter
        try:
            gyms = await RubikaGymOperatorAdapter.operator_gyms(user)
        except PermissionError:
            gyms = []
        gym = next((item for item in gyms if item['id'] == gym_id), None)
        if not gym:
            await self._operator_error(chat_id, 'FORBIDDEN')
            return
        text = (
            f'🏢 مدیریت باشگاه\n\n'
            f'🏋️ باشگاه: {gym["name"]}\n'
            f'🔑 کد باشگاه: {gym["code"]}\n\n'
            f'یکی از گزینه‌های زیر را انتخاب کنید:'
        )
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[
                self._button(f'op_list_{gym_id}', '📋 معرفی‌نامه‌ها'),
                self._button(f'op_redeem_{gym_id}', '✅ ثبت مراجعه'),
            ]),
            KeypadRow(buttons=[
                self._button(f'op_verify_{gym_id}', '🔍 بررسی اعتبار'),
                self._button(f'op_stats_{gym_id}', '📊 آمار'),
            ]),
            KeypadRow(buttons=[self._button('start', '🏠 منوی اصلی')]),
        ])
        await self._send_text_message(chat_id, text, keyboard)

    async def _operator_list_referrals(self, chat_id: str, user: RubikaUser, raw_gym_id: str) -> None:
        from gym_referrals.presentation import format_jalali
        from gym_referrals.rubika import RubikaGymOperatorAdapter
        try:
            gym_id = int(raw_gym_id)
        except (TypeError, ValueError):
            await self._operator_error(chat_id, 'INVALID_INPUT')
            return
        try:
            referrals = await RubikaGymOperatorAdapter.list_referrals(user, gym_id)
        except PermissionError:
            await self._operator_error(chat_id, 'FORBIDDEN')
            return
        if not referrals:
            text = '📋 هنوز معرفی‌نامه‌ای برای این باشگاه صادر نشده است.'
        else:
            icons = {'ACTIVE': '🟢', 'USED': '🔵', 'EXPIRED': '⚪', 'CANCELLED': '🔴', 'INVOICED': '🟣'}
            lines = ['📋 آخرین معرفی‌نامه‌های صادرشده:', '']
            for item in referrals:
                icon = icons.get(item['status'], '⚪')
                lines.append(
                    f"{icon} {item['referral_number']}\n"
                    f"   👤 فرد: {item['beneficiary']}\n"
                    f"   📅 اعتبار تا: {format_jalali(item['valid_until'])}"
                )
            text = '\n'.join(lines)
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[
                self._button(f'op_verify_{gym_id}', '🔍 بررسی اعتبار'),
                self._button(f'op_back_{gym_id}', '🔙 بازگشت'),
            ]),
        ])
        await self._send_text_message(chat_id, text, keyboard)

    async def _operator_stats(self, chat_id: str, user: RubikaUser, raw_gym_id: str) -> None:
        from gym_referrals.rubika import RubikaGymOperatorAdapter
        try:
            gym_id = int(raw_gym_id)
        except (TypeError, ValueError):
            await self._operator_error(chat_id, 'INVALID_INPUT')
            return
        try:
            stats = await RubikaGymOperatorAdapter.statistics(user, gym_id)
        except PermissionError:
            await self._operator_error(chat_id, 'FORBIDDEN')
            return
        text = (
            f'📊 آمار باشگاه\n\n'
            f'📄 کل معرفی‌نامه‌ها: {stats["total"]}\n'
            f'🟢 فعال: {stats["active"]}\n'
            f'✅ استفاده‌شده: {stats["used"]}\n'
            f'📅 استفاده در امروز: {stats["used_today"]}'
        )
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button(f'op_back_{gym_id}', '🔙 بازگشت')]),
        ])
        await self._send_text_message(chat_id, text, keyboard)

    async def _set_operator_code_step(self, user: RubikaUser, step: str, gym_id) -> None:
        @_sync_db
        def do():
            from .models import GymOperatorState
            state, _ = GymOperatorState.objects.get_or_create(rubika_user=user)
            state.update_step(step, {'gym_id': gym_id})
        await do()

    def _operator_input_keyboard(self, gym_id) -> Keypad:
        return Keypad(rows=[
            KeypadRow(buttons=[self._button(f'op_cancel_{gym_id}', '❌ انصراف')]),
            KeypadRow(buttons=[self._button('start', '🏠 منوی اصلی')]),
        ])

    async def _operator_ask_redeem(self, chat_id: str, user: RubikaUser, raw_gym_id: str) -> None:
        try:
            gym_id = int(raw_gym_id)
        except (TypeError, ValueError):
            await self._operator_error(chat_id, 'INVALID_INPUT')
            return
        await self._set_operator_code_step(user, 'redeem_wait', gym_id)
        text = (
            '✅ ثبت مراجعه‌ی حضوری\n\n'
            'شماره معرفی‌نامه یا کد آن را ارسال کنید.\n'
            'برای انصراف دکمه «انصراف» را بزنید.'
        )
        await self._send_text_message(chat_id, text, self._operator_input_keyboard(gym_id))

    async def _operator_ask_verify(self, chat_id: str, user: RubikaUser, raw_gym_id: str) -> None:
        try:
            gym_id = int(raw_gym_id)
        except (TypeError, ValueError):
            await self._operator_error(chat_id, 'INVALID_INPUT')
            return
        await self._set_operator_code_step(user, 'verify_wait', gym_id)
        text = (
            '🔍 بررسی اعتبار معرفی‌نامه\n\n'
            'شماره معرفی‌نامه یا کد آن را ارسال کنید.\n'
            'برای انصراف دکمه «انصراف» را بزنید.'
        )
        await self._send_text_message(chat_id, text, self._operator_input_keyboard(gym_id))

    async def _reset_operator_state(self, user: RubikaUser) -> None:
        @_sync_db
        def do():
            from .models import GymOperatorState
            state = GymOperatorState.objects.filter(rubika_user=user).first()
            if state:
                state.reset()
        await do()

    async def _operator_cancel_input(self, chat_id: str, user: RubikaUser, gym_id, silent: bool = False) -> None:
        await self._reset_operator_state(user)
        if silent:
            if gym_id:
                await self._show_gym_operator_panel(chat_id, user, gym_id)
            return
        await self._send_text_message(chat_id, 'عملیات لغو شد.', self._build_command_keyboard(True, operator=True))

    async def _operator_process_verify(self, chat_id: str, user: RubikaUser, code: str, gym_id) -> None:
        from gym_referrals.presentation import format_jalali
        from gym_referrals.rubika import RubikaGymOperatorAdapter
        from gym_referrals.services import ReferralError
        try:
            info = await RubikaGymOperatorAdapter.verify_code(user, gym_id, code)
        except ReferralError as exc:
            await self._reset_operator_state(user)
            await self._operator_error(chat_id, exc.code, gym_id)
            return
        except PermissionError:
            await self._reset_operator_state(user)
            await self._operator_error(chat_id, 'FORBIDDEN', gym_id)
            return
        await self._reset_operator_state(user)
        icons = {'ACTIVE': '🟢', 'USED': '🔵', 'EXPIRED': '⚪', 'CANCELLED': '🔴', 'INVOICED': '🟣'}
        text = (
            f'🔍 نتیجه استعلام\n\n'
            f'🔢 شماره معرفی: {info["referral_number"]}\n'
            f'👤 فرد: {info["beneficiary"]}\n'
            f'🧑‍💼 پرسنل صادرکننده: {info["employee"]}\n'
            f'📅 تاریخ صدور: {format_jalali(info["issue_date"])}\n'
            f'📅 اعتبار تا: {format_jalali(info["valid_until"])}\n'
            f'📌 وضعیت: {icons.get(info["status"], "⚪")} {info["status"]}'
        )
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[
                self._button(f'op_redeem_{gym_id}', '✅ ثبت مراجعه'),
                self._button(f'op_back_{gym_id}', '🔙 بازگشت'),
            ]),
        ])
        await self._send_text_message(chat_id, text, keyboard)

    async def _operator_process_redeem(self, chat_id: str, user: RubikaUser, code: str, gym_id) -> None:
        from gym_referrals.presentation import format_jalali
        from gym_referrals.rubika import RubikaGymOperatorAdapter
        from gym_referrals.services import ReferralError
        try:
            referral = await RubikaGymOperatorAdapter.redeem_code(user, gym_id, code)
        except ReferralError as exc:
            await self._reset_operator_state(user)
            await self._operator_error(chat_id, exc.code, gym_id)
            return
        except PermissionError:
            await self._reset_operator_state(user)
            await self._operator_error(chat_id, 'FORBIDDEN', gym_id)
            return
        await self._reset_operator_state(user)
        text = (
            f'✅ مراجعه با موفقیت ثبت شد.\n\n'
            f'🔢 شماره معرفی: {referral.referral_number}\n'
            f'👤 فرد: {referral.beneficiary_full_name_snapshot}\n'
            f'🏋️ باشگاه: {referral.gym.name}\n'
            f'⏰ زمان: {format_jalali(referral.redeemed_at, with_time=True)}'
        )
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[
                self._button(f'op_back_{gym_id}', '🏢 ادامه مدیریت باشگاه'),
                self._button('start', '🏠 منوی اصلی'),
            ]),
        ])
        await self._send_text_message(chat_id, text, keyboard)

    async def _operator_error(self, chat_id: str, code: str, gym_id=None) -> None:
        messages = {
            'FORBIDDEN': 'شما دسترسی مدیریتی به این باشگاه را ندارید.',
            'REFERRAL_NOT_FOUND': 'معرفی‌نامه‌ای با این کد یافت نشد.',
            'REFERRAL_GYM_MISMATCH': 'این معرفی‌نامه متعلق به باشگاه دیگری است.',
            'REFERRAL_EXPIRED': 'اعتبار معرفی‌نامه پایان یافته است.',
            'REFERRAL_CANCELLED': 'این معرفی‌نامه لغو شده است.',
            'REFERRAL_ALREADY_USED': 'این معرفی‌نامه قبلاً استفاده شده است.',
            'INVALID_INPUT': 'اطلاعات ارسالی معتبر نیست.',
            'UNKNOWN_ERROR': 'عملیات انجام نشد. لطفاً دوباره تلاش کنید.',
        }
        text = f'❌ {messages.get(code, "عملیات انجام نشد. لطفاً دوباره تلاش کنید.")}'
        rows = []
        if gym_id:
            rows.append(KeypadRow(buttons=[self._button(f'op_back_{gym_id}', '🏢 پنل باشگاه')]))
        rows.append(KeypadRow(buttons=[self._button('start', '🏠 منوی اصلی')]))
        await self._send_text_message(chat_id, text, Keypad(rows=rows))

    # --- Synchronous helper methods ---
    def _build_command_keyboard(self, connected: bool, operator: bool = False) -> Keypad:
        """ساخت کیبورد اصلی ربات با دکمه‌های مناسب بر اساس وضعیت اتصال و نقش کاربر"""
        first_row = [('start', '🏠 منوی اصلی'), ('account', '👤 حساب من')]

        if connected and operator:
            # کیبورد برای اپراتورهای باشگاه (بدون بخش‌های پرسنلی)
            second_row = [('my_gym', '🏢 باشگاه من')]
            third_row = [('help', '❓ راهنما')]
            fourth_row = []
            fifth_row = []
            sixth_row = []
        elif connected:
            # کیبورد برای کاربران متصل (پرسنل)
            second_row = [('payslip', '💰 فیش حقوقی'), ('leave_request', '🏖️ درخواست مرخصی')]
            third_row = [('voice_leave', '🎙️ مرخصی صوتی'), ('leave_inbox', '📋 کارتابل مرخصی')]
            fourth_row = [('my_leaves', '📊 وضعیت درخواست‌ها'), ('help', '❓ راهنما')]
            fifth_row = [('my_dependents', '👨‍👩‍👧 افراد تحت تکفل'), ('gym_referrals', '🏋️ معرفی به باشگاه')]
            sixth_row = [('security_regs', '🛡️ مقررات حفاظتی و آزمون')]
        else:
            # کیبورد برای کاربران غیر متصل
            second_row = [('connect', '🔗 اتصال با کد'), ('sms_connect', '📱 اتصال با پیامک')]
            third_row = [('help', '❓ راهنما')]
            fourth_row = []
            fifth_row = []
            sixth_row = []
        
        rows = [first_row, second_row, third_row]
        if fourth_row:
            rows.append(fourth_row)
        if fifth_row:
            rows.append(fifth_row)
        if sixth_row:
            rows.append(sixth_row)
        keypad_rows = [KeypadRow(buttons=[self._button(button_id, label) for button_id, label in row]) for row in rows]
        return Keypad(rows=keypad_rows)

    @staticmethod
    def _button(button_id: str, label: str):
        # ... (کد این تابع بدون تغییر باقی می‌ماند) ...
        from rubpy.bot.models import Button
        return Button(id=button_id, type=ButtonTypeEnum.SIMPLE, button_text=label)

    def _display_name(self, user: RubikaUser) -> str:
        # ... (کد این تابع بدون تغییر باقی می‌ماند) ...
        if user.first_name:
            return f'{user.first_name} {user.last_name or ""}'.strip()
        return 'کاربر گرامی'

    # ============= SMS Connection Handlers =============
    
    async def _start_sms_connection(self, chat_id: str, user: RubikaUser) -> None:
        """شروع فرایند اتصال از طریق SMS"""
        if user.user:
            message = '⚠️ شما قبلاً به حساب کاربری متصل شده‌اید.\n\nاگر می‌خواهید حساب خود را تغییر دهید، ابتدا از دکمه "قطع اتصال" استفاده کنید.'
            buttons = self._build_command_keyboard(connected=True)
            await self._send_text_message(chat_id, message, buttons)
            return
        
        # Create or get connection request state
        @_sync_db
        def init_connection_state():
            from rubika_bot.models import ConnectionRequestState
            state, created = ConnectionRequestState.objects.get_or_create(rubika_user=user)
            state.reset()
            state.update_step('national_code')
            return state
        
        await init_connection_state()
        
        # Send instructions
        message_lines = [
            '📱 اتصال از طریق پیامک',
            '',
            'برای اتصال به حساب کاربری خود از طریق پیامک، لطفاً کد ملی خود را وارد کنید:',
            '',
            '⚠️ توجه: کد ملی باید 10 رقم باشد.',
        ]
        
        # Build cancel button
        rows = [[('cancel_sms_connect', '❌ انصراف')]]
        keypad_rows = [KeypadRow(buttons=[self._button(bid, label) for bid, label in row]) for row in rows]
        keyboard = Keypad(rows=keypad_rows)
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _cancel_sms_connection(self, chat_id: str, user: RubikaUser) -> None:
        """لغو فرایند اتصال از طریق SMS"""
        @_sync_db
        def reset_state():
            from rubika_bot.models import ConnectionRequestState
            try:
                state = ConnectionRequestState.objects.get(rubika_user=user)
                state.reset()
            except ConnectionRequestState.DoesNotExist:
                pass
        
        await reset_state()
        message = '❌ فرایند اتصال لغو شد.'
        buttons = self._build_command_keyboard(connected=False)
        await self._send_text_message(chat_id, message, buttons)
    
    async def _prompt_paste_connection_code(self, chat_id: str, user: RubikaUser) -> None:
        """درخواست از کاربر برای paste کردن کد اتصال"""
        message_lines = [
            '📋 لطفاً کد اتصال دریافت شده از پیامک را در اینجا paste کنید:',
            '',
            '💡 کد شما 32 کاراکتر است و شبیه این است:',
            '`a1b2c3d4e5f6...`',
            '',
            '⏰ توجه: کد تا 60 دقیقه معتبر است.',
        ]
        keyboard = Keypad(rows=[
            KeypadRow(buttons=[self._button('start', '🏠 بازگشت به منوی اصلی')])
        ])
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _handle_sms_connection_input(self, chat_id: str, user: RubikaUser, text: str, state) -> None:
        """پردازش ورودی کاربر در فرایند اتصال از طریق SMS"""
        if state.step == 'national_code':
            await self._process_national_code(chat_id, user, text, state)
        elif state.step == 'personnel_code':
            await self._process_personnel_code(chat_id, user, text, state)
    
    async def _process_national_code(self, chat_id: str, user: RubikaUser, national_code: str, state) -> None:
        """پردازش کد ملی"""
        # تبدیل اعداد فارسی و عربی به انگلیسی
        national_code = normalize_digits(national_code.strip())
        
        # Validate national code (should be 10 digits)
        if not national_code.isdigit() or len(national_code) != 10:
            message = '❌ کد ملی نامعتبر است. لطفاً یک کد ملی 10 رقمی وارد کنید.'
            keyboard = Keypad(rows=[
                KeypadRow(buttons=[self._button('cancel_sms_connect', '❌ انصراف'), self._button('start', '🏠 منوی اصلی')])
            ])
            await self._send_text_message(chat_id, message, keyboard)
            return
        
        # Save national code and ask for personnel code
        @_sync_db
        def update_state():
            state.update_step('personnel_code', {'national_code': national_code})
        
        await update_state()
        
        message_lines = [
            '✅ کد ملی ثبت شد.',
            '',
            'اکنون لطفاً کد پرسنلی خود را وارد کنید:',
        ]
        
        # Build cancel button
        rows = [[('cancel_sms_connect', '❌ انصراف')]]
        keypad_rows = [KeypadRow(buttons=[self._button(bid, label) for bid, label in row]) for row in rows]
        keyboard = Keypad(rows=keypad_rows)
        
        await self._send_text_message(chat_id, '\n'.join(message_lines), keyboard)
    
    async def _process_personnel_code(self, chat_id: str, user: RubikaUser, personnel_code: str, state) -> None:
        """پردازش کد پرسنلی و ارسال کد اتصال از طریق SMS"""
        # تبدیل اعداد فارسی و عربی به انگلیسی
        personnel_code = normalize_digits(personnel_code.strip())
        
        # Validate personnel code
        if not personnel_code:
            message = '❌ کد پرسنلی نامعتبر است. لطفاً کد پرسنلی خود را وارد کنید:'
            
            # Build cancel button
            rows = [[('cancel_sms_connect', '❌ انصراف'), ('start', '🏠 منوی اصلی')]]
            keypad_rows = [KeypadRow(buttons=[self._button(bid, label) for bid, label in row]) for row in rows]
            keyboard = Keypad(rows=keypad_rows)
            
            await self._send_text_message(chat_id, message, keyboard)
            return
        
        # Find user by national_code and personnel_code
        @_sync_db
        def find_and_send_code():
            from accounts.models import UserProfile
            from rubika_bot.models import RubikaConnectionCode, WebhookLog
            from rubika_bot.sms_utils import send_connection_code_sms
            
            try:
                national_code = state.data.get('national_code')
                logger.info(f"🔍 جستجوی کاربر - کد ملی: {national_code}, کد پرسنلی: {personnel_code}")
                
                WebhookLog.log_info(
                    'درخواست اتصال SMS',
                    f'جستجوی کاربر با کد ملی {national_code} و کد پرسنلی {personnel_code}',
                    {'chat_id': chat_id, 'national_code': national_code, 'personnel_code': personnel_code}
                )
                
                # جستجوی کاربر: اول با کد پرسنلی، سپس بررسی کد ملی
                # (برخی سیستم‌ها کد ملی را در national_code، برخی در username ذخیره می‌کنند)
                # توجه: کد ملی و کد پرسنلی در دیتابیس ممکن است به صورت فارسی یا انگلیسی ذخیره شده باشند
                from django.db.models import Q
                
                # جستجو با national_code و personnel_code (normalize شده)
                # باید با هر دو فرمت (فارسی و انگلیسی) جستجو کنیم
                profile = UserProfile.objects.filter(
                    Q(national_code=national_code) | Q(national_code=normalize_digits(national_code)),
                    Q(personnel_code=personnel_code) | Q(personnel_code=normalize_digits(personnel_code))
                ).select_related('user').first()
                
                # اگر با national_code پیدا نشد، با username (که ممکن است کد ملی باشد) جستجو کن
                if not profile:
                    logger.info(f"🔄 جستجو با username به عنوان کد ملی...")
                    profile = UserProfile.objects.filter(
                        Q(user__username=national_code) | Q(user__username=normalize_digits(national_code)),
                        Q(personnel_code=personnel_code) | Q(personnel_code=normalize_digits(personnel_code))
                    ).select_related('user').first()
                
                if not profile:
                    # Debug: جستجوی جداگانه برای یافتن مشکل
                    # جستجو فقط با کد پرسنلی (normalize شده)
                    by_personnel_normalized = UserProfile.objects.filter(
                        Q(personnel_code=personnel_code) | Q(personnel_code=normalize_digits(personnel_code))
                    ).select_related('user').first()
                    
                    if by_personnel_normalized:
                        logger.warning(
                            f"⚠️ کاربر با کد پرسنلی {personnel_code} (normalize شده) یافت شد:\n"
                            f"   - Username: {by_personnel_normalized.user.username}\n"
                            f"   - National code field: {by_personnel_normalized.national_code}\n"
                            f"   - Personnel code in DB: {by_personnel_normalized.personnel_code}\n"
                            f"   - Input national code: {national_code}\n"
                            f"   - Input personnel code: {personnel_code}"
                        )
                    
                    # جستجو فقط با کد ملی (normalize شده)
                    by_national = UserProfile.objects.filter(
                        Q(national_code=national_code) | Q(national_code=normalize_digits(national_code)) |
                        Q(user__username=national_code) | Q(user__username=normalize_digits(national_code))
                    ).select_related('user').first()
                    
                    if by_national:
                        logger.warning(
                            f"⚠️ کاربر با کد ملی {national_code} یافت شد:\n"
                            f"   - Username: {by_national.user.username}\n"
                            f"   - National code field: {by_national.national_code}\n"
                            f"   - Personnel code in DB: {by_national.personnel_code}\n"
                            f"   - Input personnel code: {personnel_code}"
                        )
                    
                    logger.error(
                        f"❌ کاربری با کد ملی {national_code} و کد پرسنلی {personnel_code} یافت نشد.\n"
                        f"   - کد ملی normalize شده: {normalize_digits(national_code) if national_code else 'None'}\n"
                        f"   - کد پرسنلی normalize شده: {personnel_code}"
                    )
                    return None, 'کاربری با این کد ملی و کد پرسنلی یافت نشد.'
                
                logger.info(f"✅ کاربر یافت شد: {profile.user.username}, موبایل: {profile.mobile}")
                
                if not profile.mobile:
                    logger.error(f"❌ شماره موبایل برای کاربر {profile.user.username} خالی است")
                    return None, 'شماره موبایل برای این کاربر ثبت نشده است.'
                
                # Normalize mobile number (تبدیل اعداد فارسی به انگلیسی)
                mobile_normalized = normalize_digits(profile.mobile.strip())
                
                # Ensure mobile starts with 0 if it doesn't
                if mobile_normalized and not mobile_normalized.startswith('0'):
                    if mobile_normalized.startswith('98'):
                        mobile_normalized = '0' + mobile_normalized[2:]
                    elif mobile_normalized.startswith('+98'):
                        mobile_normalized = '0' + mobile_normalized[3:]
                    elif len(mobile_normalized) == 10:
                        mobile_normalized = '0' + mobile_normalized
                
                logger.info(f"📱 شماره موبایل normalize شده: {mobile_normalized} (اصلی: {profile.mobile})")
                
                # Generate connection code
                RubikaConnectionCode.objects.filter(user=profile.user, used=False).delete()
                code = RubikaConnectionCode.generate_for_user(profile.user)
                logger.info(f"🔑 کد اتصال تولید شد: {code.code}")
                
                # Send SMS
                logger.info(f"📤 شروع ارسال SMS به {mobile_normalized}")
                
                WebhookLog.log_info(
                    'ارسال کد اتصال SMS',
                    f'ارسال کد به شماره {mobile_normalized} برای کاربر {profile.user.username}',
                    {'mobile': mobile_normalized, 'mobile_original': profile.mobile, 'username': profile.user.username, 'code': code.code[:10] + '...'}
                )
                
                sms_sent = send_connection_code_sms(mobile_normalized, code.code)
                
                if sms_sent:
                    logger.info(f"✅ SMS با موفقیت ارسال شد به {mobile_normalized}")
                    WebhookLog.log_outgoing(
                        'SMS ارسال شد',
                        f'کد اتصال با موفقیت به {mobile_normalized} ارسال شد',
                        {'mobile': mobile_normalized, 'username': profile.user.username}
                    )
                    return code.code, None
                else:
                    logger.error(f"❌ خطا در ارسال SMS به {mobile_normalized} (شماره اصلی: {profile.mobile})")
                    # بررسی لاگ‌های SMS برای یافتن دلیل خطا
                    try:
                        from dashboard.models_sms import SMSLog
                        last_sms = SMSLog.objects.filter(mobile_number=mobile_normalized).order_by('-created_at').first()
                        if last_sms:
                            error_detail = f"وضعیت: {last_sms.status}, خطا: {last_sms.error_message or 'نامشخص'}"
                            logger.error(f"📋 جزئیات آخرین SMS: {error_detail}")
                            WebhookLog.log_error(
                                'خطا در ارسال SMS',
                                f'ارسال کد اتصال به {mobile_normalized} ناموفق بود - {error_detail}',
                                {'mobile': mobile_normalized, 'username': profile.user.username, 'sms_log_id': last_sms.id}
                            )
                        else:
                            WebhookLog.log_error(
                                'خطا در ارسال SMS',
                                f'ارسال کد اتصال به {mobile_normalized} ناموفق بود',
                                {'mobile': mobile_normalized, 'username': profile.user.username}
                            )
                    except Exception as log_err:
                        logger.warning(f"⚠️ خطا در بررسی لاگ SMS: {log_err}")
                    
                    return None, 'خطا در ارسال پیامک. لطفاً دوباره تلاش کنید.'
                
            except Exception as e:
                logger.exception(f"💥 Error in find_and_send_code: {e}")
                return None, 'خطایی رخ داده است. لطفاً دوباره تلاش کنید.'
        
        code, error = await find_and_send_code()
        
        if error:
            # Don't reset state - let user try again with correct personnel code
            message = f'❌ {error}\n\nلطفاً کد پرسنلی صحیح خود را وارد کنید:'
            
            # Build cancel button
            rows = [[('cancel_sms_connect', '❌ انصراف')]]
            keypad_rows = [KeypadRow(buttons=[self._button(bid, label) for bid, label in row]) for row in rows]
            keyboard = Keypad(rows=keypad_rows)
            
            await self._send_text_message(chat_id, message, keyboard)
        else:
            # Reset state only on success
            @_sync_db
            def reset_state():
                state.reset()
            
            await reset_state()
            
            message_lines = [
                '✅ پیامک حاوی لینک اتصال برای شما ارسال شد!',
                '',
                '📱 پیامک را بررسی کنید و روی لینک کلیک کنید.',
                '',
                '🔗 با کلیک روی لینک، ربات باز شده و اتصال به صورت خودکار برقرار می‌شود.',
                '',
                '⏰ این لینک تا 60 دقیقه معتبر است.',
            ]
            
            await self._send_text_message(chat_id, '\n'.join(message_lines))


class RubPyIntegrationService:
    _instance: Optional["RubPyIntegrationService"] = None

    def __init__(self) -> None:
        """
        Initialize RubPyIntegrationService with proper async/sync handling.
        
        This method is purely synchronous and safe for Celery workers.
        Client initialization is deferred to _get_or_create_client() which runs
        in an async context when actually needed.
        """
        settings_obj = RubikaBotSettings.get_solo()
        token = settings_obj.get_token_safe()
        if not token:
            raise ValueError("توکن ربات روبیکا در تنظیمات یافت نشد.")

        # Store basic attributes (synchronous, safe)
        self._token = token
        
        # Get proxy URL (synchronous operation)
        proxy_url = ''
        if hasattr(settings_obj, 'build_proxy_url'):
            proxy_url = settings_obj.build_proxy_url()
        if not proxy_url and hasattr(settings, 'RUBIKA_BOT'):
            proxy_url = settings.RUBIKA_BOT.get('PROXY_URL', '')
        self._proxy_url = proxy_url
        
        # Log proxy settings (masked)
        if proxy_url:
            masked_url = settings_obj.get_masked_proxy_url() if hasattr(settings_obj, 'get_masked_proxy_url') else 'configured'
            logger.info(f"Proxy enabled: {masked_url}")
        else:
            logger.info("No proxy configured")

        # Check if we're in an async context (e.g., Celery worker might have a loop)
        # We always create a new loop in a separate thread to avoid conflicts
        try:
            # Try to get the current event loop (might fail if no loop exists)
            current_loop = asyncio.get_running_loop()
            logger.debug("Existing event loop detected, creating new loop in separate thread")
        except RuntimeError:
            # No running loop, which is fine - we'll create one in a thread
            logger.debug("No existing event loop, creating new loop in separate thread")
        
        # Always create a new event loop in a separate thread
        # This ensures it works in both sync (Celery) and async contexts
        self._loop = asyncio.new_event_loop()
        self._loop_ready = threading.Event()
        self._loop_thread = threading.Thread(
            target=self._run_loop, name="rubpy-event-loop", daemon=True
        )
        self._loop_thread.start()
        self._loop_ready.wait()

        # Client and engine will be initialized lazily via _get_or_create_client()
        self.client: Optional[BotClient] = None
        self.engine: Optional[RubikaBotEngine] = None
        self._client_initialized = False
        self._client_init_lock = threading.Lock()
    
    async def _get_or_create_client(self) -> BotClient:
        """
        Lazy initialization of the BotClient and ProxyConnector.
        
        This method must be called from an async context (within the event loop).
        It creates the ProxyConnector and BotClient only when needed, avoiding
        the "no running event loop" error in Celery workers.
        
        Returns:
            The initialized BotClient instance
        """
        # Double-check locking pattern for thread safety
        if self._client_initialized and self.client is not None:
            return self.client
        
        with self._client_init_lock:
            # Check again after acquiring lock
            if self._client_initialized and self.client is not None:
                return self.client
            
            # Now we're in async context, safe to create ProxyConnector
            connector = None
            if self._proxy_url:
                if ProxyConnector is None:
                    logger.warning("Proxy URL defined but aiohttp_socks is not installed; continuing without proxy.")
                else:
                    try:
                        # This is now safe because we're in an async context
                        connector = ProxyConnector.from_url(self._proxy_url)
                        # Get settings for masked logging
                        settings_obj = RubikaBotSettings.get_solo()
                        masked_url = settings_obj.get_masked_proxy_url()
                        logger.info(f"Proxy connector created successfully: {masked_url}")
                        print(f"[RUBIKA_BOT] Proxy connector created: {masked_url}", flush=True)
                    except Exception as exc:
                        logger.error("Failed to create proxy connector: %s", exc, exc_info=True)
                        print(f"[RUBIKA_BOT] ERROR: Failed to create proxy connector: {exc}", flush=True)
            
            # Create BotClient
            self.client = BotClient(
                token=self._token,
                use_webhook=True,  # استفاده از webhook mode برای سرعت بالاتر
                timeout=BOT_REQUEST_TIMEOUT,
                connector=connector,
            )
            self.engine = RubikaBotEngine(self.client)
            self._register_handlers()
            await self.client.start()
            
            self._client_initialized = True
            logger.info("RubPy client initialized successfully")
            return self.client
    
    def _ensure_client_initialized(self) -> None:
        """
        Ensure the client is initialized before use.
        This is a synchronous wrapper that calls the async initialization.
        """
        if not self._client_initialized or self.client is None:
            self._run_sync(self._get_or_create_client())
    
    # ... (متدهای get_instance, reset, handle_webhook_payload, و ... بدون تغییر باقی می‌مانند) ...
    @classmethod
    def get_instance(cls) -> "RubPyIntegrationService":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        if cls._instance:
            try:
                if cls._instance.client is not None:
                    cls._instance._run_sync(cls._instance.client.stop())
            except Exception:
                logger.exception("Failed to stop RubPy client cleanly")
            cls._instance._shutdown_loop()
        cls._instance = None

    def handle_webhook_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        # Ensure client is initialized before processing
        self._ensure_client_initialized()
        updates = list(self._coerce_updates(payload))
        if not updates:
            WebhookLog.log_warning('وبهوک بدون آپدیت', 'هیچ آپدیتی در payload نبود', payload)
            return {'ok': True, 'processed': 0}
        for update in updates:
            try:
                # Call engine handlers directly instead of process_update
                # process_update doesn't return a coroutine, so we call the async handlers directly
                if isinstance(update, InlineMessage):
                    self._run_sync(self.engine.handle_inline(update))
                elif isinstance(update, Update):
                    self._run_sync(self.engine.handle_update(update))
                else:
                    logger.warning("Unknown update type: %s", type(update))
            except Exception as exc:
                logger.exception("Failed to process update: %s", exc)
                WebhookLog.log_error('خطا در پردازش به‌روزرسانی', str(exc), {'payload': payload})
        return {'ok': True, 'processed': len(updates)}

    def send_text_message(self, chat_id: str, text: str) -> None:
        # Ensure client is initialized before sending
        self._ensure_client_initialized()
        # Use engine's async method instead of client's sync wrapper
        # The engine method properly handles the async call within our event loop
        self._run_sync(self.engine._send_text_message(chat_id, text))

    def update_endpoints(self, webhook_url: str) -> Dict[str, Any]:
        # Ensure client is initialized before updating endpoints
        self._ensure_client_initialized()
        results = {}
        all_ok = True
        for update_type in ("ReceiveUpdate", "ReceiveInlineMessage", "ReceiveQuery"):
            try:
                response = self._run_sync(
                    self.client.update_bot_endpoints(webhook_url, update_type)
                )
                results[update_type] = response
            except Exception as exc:
                results[update_type] = {'status': 'ERROR', 'detail': str(exc)}
                all_ok = False
        return {'ok': all_ok, 'results': results}

    def fetch_webhook_info(self) -> Dict[str, Any]:
        # Ensure client is initialized before fetching info
        self._ensure_client_initialized()
        try:
            result = self._run_sync(self.client._make_request("getBotEndpoint", {}))
            return {'ok': True, 'data': result}
        except APIException as exc:
            return {'ok': False, 'error': exc.status, 'detail': exc.dev_message}
        except Exception as exc:
            return {'ok': False, 'error': str(exc)}

    def _register_handlers(self) -> None:
        # THE HANDLER ITSELF MUST BE ASYNC
        # Note: This method is called from _get_or_create_client() after client is created
        if self.client is None:
            raise RuntimeError("Cannot register handlers: client is not initialized")
        @self.client.on_update()
        async def _generic_handler(bot: BotClient, update: Union[Update, InlineMessage]) -> None:
            close_old_connections()
            try:
                if isinstance(update, InlineMessage):
                    await self.engine.handle_inline(update)
                elif isinstance(update, Update):
                    await self.engine.handle_update(update)
            except Exception as exc:
                logger.exception("Error handling update: %s", exc)
                await _sync_db(WebhookLog.log_error)('خطای هندلر', str(exc), {'update': getattr(update, '_raw_payload', {})})
            finally:
                close_old_connections()

    def _coerce_updates(self, payload: Dict[str, Any]) -> Iterable[Union[Update, InlineMessage]]:
        # Ensure client is initialized before parsing updates
        if self.client is None:
            self._ensure_client_initialized()
        if 'update' in payload:
            update = self.client._parse_update(payload['update'])
            if update: setattr(update, "_raw_payload", payload); yield update
        if 'inline_message' in payload:
            # Parse inline message manually since _parse_inline_message may not exist
            try:
                inline_data = payload['inline_message']
                inline = InlineMessage(
                    message_id=_safe_str(inline_data.get('message_id')),
                    text=inline_data.get('text', ''),
                    chat_id=_safe_str(inline_data.get('chat_id')),
                    sender_id=_safe_str(inline_data.get('sender_id')),
                    aux_data=inline_data.get('aux_data'),
                )
                setattr(inline, "_raw_payload", payload)
                yield inline
            except Exception as exc:
                logger.warning("Failed to parse inline_message: %s", exc)
        if 'message' in payload and 'update' not in payload:
            legacy_update = self._from_legacy_message(payload)
            if legacy_update: yield legacy_update
        if 'query' in payload and 'update' not in payload:
            query_update = self._from_legacy_query(payload)
            if query_update: yield query_update

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        # The readiness event must be signalled from inside the loop itself.
        # Setting it before ``run_forever()`` leaves a window where the
        # constructor has returned but the loop is not running yet, and
        # ``_run_sync`` then fails with "Event loop is not running".
        self._loop.call_soon_threadsafe(self._loop_ready.set)
        self._loop.run_forever()

    def _run_sync(self, awaitable: Awaitable[Any]) -> Any:
        """
        Safely run an async coroutine from a sync context (e.g., Celery task).
        
        This method uses run_coroutine_threadsafe to execute the coroutine in
        the service's dedicated event loop thread, making it safe to call from
        synchronous Celery workers.
        
        Args:
            awaitable: The coroutine to execute
            
        Returns:
            The result of the coroutine
            
        Raises:
            RuntimeError: If the event loop is not running or closed
        """
        # Ensure the loop is running and ready
        if not self._loop.is_running():
            if not self._loop_ready.is_set():
                # The loop thread is still starting up; give it a moment.
                self._loop_ready.wait(timeout=LOOP_STARTUP_TIMEOUT_SECONDS)
            if not self._loop.is_running():
                raise RuntimeError("Event loop is not running. Service may not be initialized properly.")
        
        try:
            future: Future = asyncio.run_coroutine_threadsafe(awaitable, self._loop)
            return future.result(timeout=300)  # 5 minute timeout for safety
        except RuntimeError as e:
            # Handle case where loop might be closed or not accessible
            logger.error(f"Error running coroutine in event loop: {e}", exc_info=True)
            raise RuntimeError(f"Failed to execute async operation: {e}") from e

    async def _close_loop_connections(self) -> None:
        """Close the Django connection owned by the RubPy loop context."""

        @database_sync_to_async
        def close_connections() -> None:
            connections.close_all()

        await close_connections()

    def close_database_connections(self) -> None:
        """Release both the Celery-thread and RubPy-loop DB connections."""

        if self._loop.is_running():
            self._run_sync(self._close_loop_connections())
        close_old_connections()
        connections.close_all()

    def _shutdown_loop(self) -> None:
        if not hasattr(self, "_loop"):
            return

        if self._loop.is_running():
            def _stop_loop() -> None:
                for task in asyncio.all_tasks():
                    task.cancel()
                self._loop.stop()

            self._loop.call_soon_threadsafe(_stop_loop)
            self._loop_thread.join(timeout=5)

        if not self._loop.is_closed():
            self._loop.close()
    
    # ... (متدهای _from_legacy_message و _from_legacy_query بدون تغییر باقی می‌مانند) ...
    def _from_legacy_message(self, payload: Dict[str, Any]) -> Optional[Update]:
        # Ensure client is initialized before parsing
        if self.client is None:
            self._ensure_client_initialized()
        message_data = payload.get('message', {})
        chat_data = message_data.get('chat', {})
        chat_id = _safe_str(chat_data.get('chat_id') or chat_data.get('id'))
        if not chat_id: return None
        message_dict = {"message_id": _safe_str(message_data.get('message_id')), "text": message_data.get('text'), "sender_id": _safe_str((message_data.get('user') or {}).get('guid')), "aux_data": message_data.get('aux_data'),}
        update_dict = {"type": "NewMessage", "chat_id": chat_id, "new_message": message_dict,}
        parsed = self.client._parse_update(update_dict)
        if parsed: setattr(parsed, "_raw_payload", payload)
        return parsed
    def _from_legacy_query(self, payload: Dict[str, Any]) -> Optional[Update]:
        # Ensure client is initialized before parsing
        if self.client is None:
            self._ensure_client_initialized()
        query_data = payload.get('query', {})
        chat_id = _safe_str(query_data.get('chat_id'))
        if not chat_id: return None
        message_dict = {"message_id": _safe_str(query_data.get('query_id')), "text": "", "sender_id": chat_id, "aux_data": {'button_id': query_data.get('button_id')},}
        update_dict = {"type": "NewMessage", "chat_id": chat_id, "new_message": message_dict,}
        parsed = self.client._parse_update(update_dict)
        if parsed: setattr(parsed, "_raw_payload", payload)
        return parsed
