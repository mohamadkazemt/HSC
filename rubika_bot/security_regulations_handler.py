"""Rubika bot interactive handler for reading, acknowledging, and taking exams
on the official MIDHCO protective regulations (security_regulations app).

Shares the exact same database models (SecurityDocument, RegulationAcknowledgment,
RegulationExamAttempt) as the web portal so HR reports and certificates are unified.
"""

from __future__ import annotations

import logging
import random
import time
from django.core.cache import cache
from django.utils import timezone
from rubpy.bot.models import Keypad, KeypadRow

from rubika_bot.models import RubikaUser, SecurityRegulationBotState
from security_regulations.models import (
    RegulationAcknowledgment,
    RegulationExamAttempt,
    SecurityDocument,
)
from security_regulations.services import (
    get_min_read_seconds,
    get_user_document_summary,
    get_user_snapshot,
)

logger = logging.getLogger(__name__)

SITE_BASE_URL = 'https://miepcoj.ir'
MAX_MESSAGE_CHARS = 3400
OPT_LABELS = {'a': 'الف', 'b': 'ب', 'c': 'ج', 'd': 'د'}


def _chunk_text(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ''
    for line in text.split('\n'):
        if len(current) + len(line) + 1 > limit and current:
            chunks.append(current)
            current = line
        else:
            current = f'{current}\n{line}' if current else line
    if current:
        chunks.append(current)
    return chunks


def _get_hub_data(django_user):
    docs = list(SecurityDocument.objects.filter(is_active=True).order_by('order', 'id'))
    return [get_user_document_summary(django_user, doc) for doc in docs]


def _get_doc_data(django_user, doc_id: int):
    doc = SecurityDocument.objects.filter(pk=doc_id, is_active=True).first()
    if not doc:
        return None
    return get_user_document_summary(django_user, doc)


def _mark_read_started(user_id: int, doc_id: int) -> float:
    key = f'sec_reg_bot_read_start:{user_id}:{doc_id}'
    started_at = cache.get(key)
    if started_at is None:
        started_at = time.time()
        cache.set(key, started_at, timeout=86400)
    return float(started_at)


def _remaining_read_seconds(user_id: int, doc: SecurityDocument) -> int:
    key = f'sec_reg_bot_read_start:{user_id}:{doc.id}'
    started_at = cache.get(key)
    min_sec = get_min_read_seconds(doc)
    if started_at is None:
        return min_sec
    elapsed = max(0, int(time.time() - float(started_at)))
    return max(0, min_sec - elapsed)


def _record_rubika_ack(django_user, doc_id: int, *, enforce_timer: bool = True):
    doc = SecurityDocument.objects.filter(pk=doc_id, is_active=True).first()
    if not doc:
        return None, False, 0
    existing = RegulationAcknowledgment.objects.filter(user=django_user, document=doc).first()
    if existing:
        return get_user_document_summary(django_user, doc), False, 0
    if enforce_timer:
        remaining = _remaining_read_seconds(django_user.id, doc)
        if remaining > 0:
            return get_user_document_summary(django_user, doc), False, remaining
    snapshot = get_user_snapshot(django_user)
    RegulationAcknowledgment.objects.create(
        user=django_user,
        document=doc,
        acknowledged_at=timezone.now(),
        source='rubika',
        user_agent='Rubika Bot',
        **snapshot,
    )
    cache.delete(f'sec_reg_bot_read_start:{django_user.id}:{doc.id}')
    return get_user_document_summary(django_user, doc), True, 0


def _start_exam_state(rubika_user: RubikaUser, doc_id: int):
    doc = SecurityDocument.objects.filter(pk=doc_id, is_active=True).first()
    if not doc:
        return {'error': 'not_found'}
    ack = RegulationAcknowledgment.objects.filter(user=rubika_user.user, document=doc).first()
    if not ack:
        return {'error': 'need_ack', 'doc': doc}
    questions = list(doc.questions.filter(is_active=True).order_by('order', 'id'))
    if not questions:
        return {'error': 'no_questions', 'doc': doc}
    random.shuffle(questions)
    state, _ = SecurityRegulationBotState.objects.get_or_create(rubika_user=rubika_user)
    state.document_slug = doc.slug
    state.question_index = 0
    state.answers = {'_order': [q.id for q in questions], '_responses': {}}
    state.is_active = True
    state.save(update_fields=('document_slug', 'question_index', 'answers', 'is_active', 'updated_at'))
    return {
        'error': None,
        'doc': doc,
        'question': questions[0],
        'index': 0,
        'total': len(questions),
    }


def _submit_exam_answer(rubika_user: RubikaUser, q_id: int, option: str):
    state = SecurityRegulationBotState.objects.filter(rubika_user=rubika_user, is_active=True).first()
    if not state or not state.document_slug:
        return {'error': 'no_active_exam'}
    doc = SecurityDocument.objects.filter(slug=state.document_slug, is_active=True).first()
    if not doc:
        state.reset()
        return {'error': 'not_found'}
    all_questions = list(doc.questions.filter(is_active=True).order_by('order', 'id'))
    if not all_questions:
        state.reset()
        return {'error': 'no_questions'}

    q_by_id = {q.id: q for q in all_questions}
    raw_answers = dict(state.answers or {})
    if '_order' in raw_answers:
        saved_order = raw_answers.get('_order') or []
        questions = [q_by_id[qid] for qid in saved_order if qid in q_by_id]
        if len(questions) != len(all_questions):
            questions = all_questions
        responses = dict(raw_answers.get('_responses') or {})
    else:
        questions = all_questions
        responses = raw_answers

    responses[str(q_id)] = option
    next_index = state.question_index + 1

    # Guard against tapping an old button from a previous question
    current_q = questions[state.question_index] if state.question_index < len(questions) else None
    if current_q and current_q.id != q_id:
        return {
            'error': None,
            'finished': False,
            'doc': doc,
            'question': current_q,
            'index': state.question_index,
            'total': len(questions),
        }

    if next_index < len(questions):
        state.answers = {'_order': [q.id for q in questions], '_responses': responses}
        state.question_index = next_index
        state.save(update_fields=('answers', 'question_index', 'updated_at'))
        return {
            'error': None,
            'finished': False,
            'doc': doc,
            'question': questions[next_index],
            'index': next_index,
            'total': len(questions),
        }

    # Final question answered -> grade and persist RegulationExamAttempt
    correct_count = 0
    answers_detail = []
    for idx, q in enumerate(questions, start=1):
        selected = (responses.get(str(q.id)) or '').strip().lower()
        is_correct = selected == q.correct_option
        if is_correct:
            correct_count += 1
        answers_detail.append({
            'question_id': q.id,
            'order': idx,
            'article_ref': q.article_ref,
            'text': q.text,
            'selected': selected,
            'selected_label': f"{OPT_LABELS.get(selected, '—')}) {q.get_option_text(selected)}" if selected else '—',
            'correct': q.correct_option,
            'correct_label': f"{OPT_LABELS.get(q.correct_option, '—')}) {q.get_option_text(q.correct_option)}",
            'is_correct': is_correct,
            'explanation': q.explanation,
        })

    total_questions = len(questions)
    score_percent = round((correct_count / total_questions) * 100) if total_questions else 0
    passed = score_percent >= doc.pass_score
    prev_count = RegulationExamAttempt.objects.filter(user=rubika_user.user, document=doc).count()
    snapshot = get_user_snapshot(rubika_user.user)

    attempt = RegulationExamAttempt.objects.create(
        user=rubika_user.user,
        document=doc,
        attempt_number=prev_count + 1,
        started_at=timezone.now(),
        submitted_at=timezone.now(),
        total_questions=total_questions,
        correct_count=correct_count,
        score_percent=score_percent,
        passed=passed,
        answers_json=answers_detail,
        user_agent='Rubika Bot',
        **snapshot,
    )
    state.reset()
    return {
        'error': None,
        'finished': True,
        'doc': doc,
        'attempt': attempt,
    }


def _cancel_exam_state(rubika_user: RubikaUser):
    SecurityRegulationBotState.objects.filter(rubika_user=rubika_user).update(
        is_active=False, document_slug='', question_index=0, answers={}
    )


async def show_security_regs_hub(service, chat_id: str, user: RubikaUser, sync_db) -> None:
    if not user.user:
        await service._send_text_message(
            chat_id,
            '⚠️ برای مطالعه، تأیید رویت و شرکت در آزمون مقررات حفاظتی، ابتدا حساب کاربری خود را متصل کنید.',
            service._build_command_keyboard(connected=False),
        )
        return

    summaries = await sync_db(_get_hub_data)(user.user)
    if not summaries:
        await service._send_text_message(
            chat_id,
            'ℹ️ در حال حاضر جزوه مقررات حفاظتی فعالی در سامانه ثبت نشده است.',
            service._build_command_keyboard(connected=True),
        )
        return

    lines = [
        '🛡️ *آموزش، تأیید رویت و آزمون مقررات حفاظتی*',
        '📌 ابلاغیه رسمی هلدینگ میدکو (نامه O-1405-7948)',
        '🎓 با مطالعه، ثبت تأیید رویت و قبولی در آزمون، *امتیاز آموزشی* و نتیجه آزمون در پرونده خدمتی شما درج می‌شود.',
        '',
        '━━━━━━━━━━━━━━━━',
    ]
    rows = []
    for item in summaries:
        doc = item['document']
        ack_txt = f"✅ تأیید رویت شده ({item['ack_jalali']})" if item['ack'] else '⏳ در انتظار تأیید رویت'
        if item['passed']:
            exam_txt = f"🏆 قبول ({item['best_score']}%)"
        elif item['best_attempt']:
            exam_txt = f"🔁 مردود — بالاترین: {item['best_score']}%"
        else:
            exam_txt = '📝 آزمون نداده'
        lines.append(f"📘 *{doc.title}*")
        lines.append(f"   • {doc.section_count} بخش / {doc.article_count} ماده / {item['question_count']} سؤال")
        lines.append(f"   • رویت: {ack_txt}")
        lines.append(f"   • آزمون: {exam_txt}")
        lines.append('')
        rows.append([service._button(f'sec_doc:{doc.id}', f"📘 {doc.short_title or doc.title}")])

    lines.append(f'🌐 مطالعه و آزمون از طریق سایت:\n{SITE_BASE_URL}/security-regulations/')
    rows.append([service._button('start', '🏠 بازگشت به منوی اصلی')])
    await service._send_text_message(chat_id, '\n'.join(lines), Keypad(rows=[KeypadRow(buttons=r) for r in rows]))


async def show_security_doc(service, chat_id: str, user: RubikaUser, doc_id: int, sync_db) -> None:
    if not user.user:
        await service._send_text_message(chat_id, '⚠️ ابتدا حساب کاربری خود را متصل کنید.')
        return

    summary = await sync_db(_get_doc_data)(user.user, doc_id)
    if not summary:
        await service._send_text_message(chat_id, '❌ جزوه مورد نظر یافت نشد.')
        return

    doc = summary['document']
    if not summary['ack']:
        _mark_read_started(user.user.id, doc.id)
    sections = doc.sections_json or []
    lines = [
        f"📘 *{doc.title}*",
        f"📄 مرجع: نامه {doc.letter_ref} مورخ {doc.letter_date}",
        f"📊 تعداد: {doc.section_count} بخش، {doc.article_count} ماده | حدنصاب قبولی: {doc.pass_score}%",
        '',
        doc.description,
        '',
    ]
    if summary['ack']:
        lines.append(f"✅ *رویت و مطالعه شما در تاریخ {summary['ack_jalali']} ثبت شده است.*")
    else:
        min_sec = get_min_read_seconds(doc)
        lines.append(
            f'⚠️ *لطفاً بخش‌های زیر را مطالعه کنید (حداقل زمان مطالعه: {min_sec} ثانیه) '
            'و پس از پایان زمان، دکمه «مطالعه کردم و تأیید رویت می‌کنم» را بزنید.*'
        )

    lines.append(f"\n🌐 لینک مستقیم در سایت:\n{SITE_BASE_URL}/security-regulations/{doc.slug}/?src=rubika")

    rows = []
    # Section quick-read buttons (2 per row)
    sec_buttons = []
    for idx, sec in enumerate(sections):
        short_label = sec.get('title', f'بخش {idx + 1}')
        if len(short_label) > 20:
            short_label = short_label[:19] + '…'
        sec_buttons.append(service._button(f'sec_sec:{doc.id}:{idx}', f"{sec.get('number', idx + 1)}. {short_label}"))
        if len(sec_buttons) == 2:
            rows.append(sec_buttons)
            sec_buttons = []
    if sec_buttons:
        rows.append(sec_buttons)

    if summary['ack']:
        if summary['question_count']:
            label = '🔁 شرکت مجدد در آزمون' if summary['passed'] else '📝 شروع آزمون در ربات'
            rows.append([service._button(f'sec_exam_start:{doc.id}', label)])
    else:
        rows.append([service._button(f'sec_ack:{doc.id}', '✅ مطالعه کردم و تأیید رویت می‌کنم')])

    rows.append([
        service._button('security_regs', '🔙 لیست جزوه‌ها'),
        service._button('start', '🏠 منوی اصلی'),
    ])
    await service._send_text_message(chat_id, '\n'.join(lines), Keypad(rows=[KeypadRow(buttons=r) for r in rows]))


async def show_security_section(service, chat_id: str, user: RubikaUser, doc_id: int, sec_idx: int, sync_db) -> None:
    if not user.user:
        return
    summary = await sync_db(_get_doc_data)(user.user, doc_id)
    if not summary:
        await service._send_text_message(chat_id, '❌ جزوه مورد نظر یافت نشد.')
        return
    doc = summary['document']
    if not summary['ack']:
        _mark_read_started(user.user.id, doc.id)
    sections = doc.sections_json or []
    if sec_idx < 0 or sec_idx >= len(sections):
        await show_security_doc(service, chat_id, user, doc_id, sync_db)
        return

    sec = sections[sec_idx]
    header = f"📖 *{doc.short_title or doc.title}*\n🔹 *بخش {sec.get('number', sec_idx + 1)} — {sec.get('title', '')}*\n"
    body_lines = [f"\n{art.get('number')}- {art.get('text')}" for art in (sec.get('articles') or [])]
    chunks = _chunk_text(header + '\n'.join(body_lines))

    nav_rows = []
    prev_next = []
    if sec_idx > 0:
        prev_next.append(service._button(f'sec_sec:{doc.id}:{sec_idx - 1}', '◀️ بخش قبلی'))
    if sec_idx + 1 < len(sections):
        prev_next.append(service._button(f'sec_sec:{doc.id}:{sec_idx + 1}', 'بخش بعدی ▶️'))
    if prev_next:
        nav_rows.append(prev_next)

    if summary['ack']:
        if summary['question_count']:
            nav_rows.append([service._button(f'sec_exam_start:{doc.id}', '📝 شروع آزمون در ربات')])
    else:
        nav_rows.append([service._button(f'sec_ack:{doc.id}', '✅ مطالعه کردم و تأیید رویت می‌کنم')])

    nav_rows.append([service._button(f'sec_doc:{doc.id}', '🔙 بازگشت به جزوه')])
    keypad = Keypad(rows=[KeypadRow(buttons=r) for r in nav_rows])

    for i, chunk in enumerate(chunks):
        await service._send_text_message(chat_id, chunk, keypad if i == len(chunks) - 1 else None)


async def acknowledge_security_doc(service, chat_id: str, user: RubikaUser, doc_id: int, sync_db) -> None:
    if not user.user:
        return
    summary, created, remaining = await sync_db(_record_rubika_ack)(user.user, doc_id)
    if not summary:
        await service._send_text_message(chat_id, '❌ جزوه مورد نظر یافت نشد.')
        return
    doc = summary['document']
    if remaining > 0:
        await service._send_text_message(
            chat_id,
            f'⏳ لطفاً ابتدا متن مقررات را مطالعه کنید.\n'
            f'زمان باقی‌مانده برای فعال‌سازی تأیید رویت: *{remaining} ثانیه*\n\n'
            f'پس از اتمام این زمان، مجدداً دکمه «✅ مطالعه کردم و تأیید رویت می‌کنم» را بزنید.',
            Keypad(rows=[
                KeypadRow(buttons=[service._button(f'sec_sec:{doc.id}:0', '📖 مطالعه بخش اول')]),
                KeypadRow(buttons=[service._button(f'sec_ack:{doc.id}', '✅ مطالعه کردم و تأیید رویت می‌کنم')]),
                KeypadRow(buttons=[service._button(f'sec_doc:{doc.id}', '🔙 بازگشت به جزوه')]),
            ]),
        )
        return
    if created:
        msg = (
            f"✅ *تأییدیه رویت و مطالعه شما ثبت شد!*\n\n"
            f"📘 جزوه: {doc.title}\n"
            f"📅 زمان ثبت: {summary['ack_jalali']}\n"
            f"📌 این تأییدیه به صورت رسمی در سامانه و پرونده خدمتی شما مستندسازی شد.\n\n"
            f"اکنون می‌توانید برای دریافت *امتیاز آموزشی* در آزمون کوتاه شرکت کنید:"
        )
    else:
        msg = f"ℹ️ تأییدیه رویت شما برای «{doc.title}» پیش‌تر ثبت شده است ({summary['ack_jalali']})."

    rows = []
    if summary['question_count']:
        rows.append([service._button(f'sec_exam_start:{doc.id}', '📝 شروع آزمون در ربات')])
    rows.append([
        service._button(f'sec_doc:{doc.id}', '🔙 بازگشت به جزوه'),
        service._button('security_regs', '🛡️ لیست جزوه‌ها'),
    ])
    await service._send_text_message(chat_id, msg, Keypad(rows=[KeypadRow(buttons=r) for r in rows]))


def _build_question_payload(service, doc, q, index: int, total: int) -> tuple[str, Keypad]:
    ref = f" ({q.article_ref})" if q.article_ref else ''
    lines = [
        f"📝 *آزمون: {doc.short_title or doc.title}*",
        f"سؤال {index + 1} از {total}{ref}",
        '',
        f"❓ *{q.text}*",
        '',
        f"الف) {q.option_a}",
        f"ب) {q.option_b}",
        f"ج) {q.option_c}",
        f"د) {q.option_d}",
    ]
    keypad = Keypad(rows=[
        KeypadRow(buttons=[
            service._button(f'sec_ans:{q.id}:a', 'الف'),
            service._button(f'sec_ans:{q.id}:b', 'ب'),
        ]),
        KeypadRow(buttons=[
            service._button(f'sec_ans:{q.id}:c', 'ج'),
            service._button(f'sec_ans:{q.id}:d', 'د'),
        ]),
        KeypadRow(buttons=[
            service._button('sec_exam_cancel', '❌ انصراف از آزمون'),
        ]),
    ])
    return '\n'.join(lines), keypad


async def start_security_exam(service, chat_id: str, user: RubikaUser, doc_id: int, sync_db) -> None:
    if not user.user:
        return
    result = await sync_db(_start_exam_state)(user, doc_id)
    err = result.get('error')
    if err == 'need_ack':
        doc = result['doc']
        await service._send_text_message(
            chat_id,
            '⚠️ برای شروع آزمون ابتدا باید مطالعه و رویت جزوه را تأیید کنید.',
            Keypad(rows=[
                KeypadRow(buttons=[service._button(f'sec_ack:{doc.id}', '✅ مطالعه کردم و تأیید رویت می‌کنم')]),
                KeypadRow(buttons=[service._button(f'sec_doc:{doc.id}', '🔙 بازگشت به جزوه')]),
            ]),
        )
        return
    if err:
        await service._send_text_message(chat_id, '❌ امکان شروع آزمون برای این جزوه در حال حاضر وجود ندارد.')
        return

    text, keypad = _build_question_payload(service, result['doc'], result['question'], result['index'], result['total'])
    await service._send_text_message(chat_id, text, keypad)


async def handle_security_answer(service, chat_id: str, user: RubikaUser, q_id: int, option: str, sync_db) -> None:
    if not user.user or option not in ('a', 'b', 'c', 'd'):
        return
    result = await sync_db(_submit_exam_answer)(user, q_id, option)
    if result.get('error'):
        await service._send_text_message(
            chat_id,
            'ℹ️ آزمون فعالی یافت نشد. از منوی زیر دوباره اقدام کنید.',
            Keypad(rows=[KeypadRow(buttons=[service._button('security_regs', '🛡️ مقررات حفاظتی و آزمون')])]),
        )
        return

    if not result.get('finished'):
        text, keypad = _build_question_payload(service, result['doc'], result['question'], result['index'], result['total'])
        await service._send_text_message(chat_id, text, keypad)
        return

    doc = result['doc']
    attempt = result['attempt']
    if attempt.passed:
        status_line = '🏆 *نتیجه: قبول شده — ثبت در پرونده خدمتی و احتساب امتیاز آموزشی*'
    else:
        status_line = f'⚠️ *نتیجه: مردود (حدنصاب قبولی {doc.pass_score}%)* — می‌توانید مجدداً آزمون دهید.'

    lines = [
        f'📊 *کارنامه آزمون: {doc.title}*',
        status_line,
        '',
        f'🎯 نمره: *{attempt.score_percent}%* ({attempt.correct_count} صحیح از {attempt.total_questions} سؤال)',
        f'🔁 شماره تلاش: {attempt.attempt_number}',
        '',
        f'🖨️ گواهی چاپی پرونده خدمتی:\n{SITE_BASE_URL}/security-regulations/certificate/{doc.slug}/{user.user_id}/',
    ]

    missed = [a for a in (attempt.answers_json or []) if not a.get('is_correct')]
    if missed:
        lines.append('\n━━━━━━━━━━━━━━━━\n📌 *مرور سؤالات اشتباه:*')
        for item in missed[:5]:
            ref = f" ({item.get('article_ref')})" if item.get('article_ref') else ''
            lines.append(f"\n• سؤال {item.get('order')}{ref}: {item.get('text')}\n  ✅ پاسخ صحیح: {item.get('correct_label')}")

    rows = []
    if not attempt.passed:
        rows.append([service._button(f'sec_exam_start:{doc.id}', '🔁 تلاش مجدد در آزمون')])
    rows.append([
        service._button('security_regs', '🛡️ لیست جزوه‌ها'),
        service._button('start', '🏠 منوی اصلی'),
    ])
    keypad = Keypad(rows=[KeypadRow(buttons=r) for r in rows])
    chunks = _chunk_text('\n'.join(lines))
    for i, chunk in enumerate(chunks):
        await service._send_text_message(chat_id, chunk, keypad if i == len(chunks) - 1 else None)


async def handle_security_button(service, chat_id: str, button_id: str, user: RubikaUser, sync_db) -> bool:
    """Dispatch all security-regulation bot callbacks. Returns True if handled."""
    if button_id == 'security_regs':
        await show_security_regs_hub(service, chat_id, user, sync_db)
        return True
    if button_id == 'sec_exam_cancel':
        await sync_db(_cancel_exam_state)(user)
        await show_security_regs_hub(service, chat_id, user, sync_db)
        return True
    if button_id.startswith('sec_doc:'):
        try:
            doc_id = int(button_id.split(':', 1)[1])
        except ValueError:
            return True
        await show_security_doc(service, chat_id, user, doc_id, sync_db)
        return True
    if button_id.startswith('sec_sec:'):
        parts = button_id.split(':')
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            await show_security_section(service, chat_id, user, int(parts[1]), int(parts[2]), sync_db)
        return True
    if button_id.startswith('sec_ack:'):
        try:
            doc_id = int(button_id.split(':', 1)[1])
        except ValueError:
            return True
        await acknowledge_security_doc(service, chat_id, user, doc_id, sync_db)
        return True
    if button_id.startswith('sec_exam_start:'):
        try:
            doc_id = int(button_id.split(':', 1)[1])
        except ValueError:
            return True
        await start_security_exam(service, chat_id, user, doc_id, sync_db)
        return True
    if button_id.startswith('sec_ans:'):
        parts = button_id.split(':')
        if len(parts) == 3 and parts[1].isdigit():
            await handle_security_answer(service, chat_id, user, int(parts[1]), parts[2].lower(), sync_db)
        return True
    return False
