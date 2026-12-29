"""Helper services for security regulations acknowledgment, exam grading, and HR reporting."""

from __future__ import annotations

from io import BytesIO

import jdatetime
from django.contrib.auth.models import User
from django.db.models import Q
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from accounts.models import UserProfile

from .models import RegulationAcknowledgment, RegulationExamAttempt, SecurityDocument


def get_client_ip(request) -> str | None:
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR')


def get_user_agent(request) -> str:
    return (request.META.get('HTTP_USER_AGENT') or '')[:500]


def get_user_snapshot(user: User) -> dict[str, str]:
    profile = UserProfile.objects.select_related('section').filter(user=user).first()
    full_name = (user.get_full_name() or '').strip() or user.username
    personnel_code = (getattr(profile, 'personnel_code', '') or '').strip() if profile else ''
    national_code = (getattr(profile, 'national_code', '') or '').strip() if profile else ''
    section_name = ''
    if profile and profile.section:
        section_name = getattr(profile.section, 'name', '') or str(profile.section)
    return {
        'full_name_snapshot': full_name[:200],
        'personnel_code_snapshot': personnel_code[:32],
        'national_code_snapshot': national_code[:20],
        'section_name_snapshot': section_name[:200],
    }


def to_jalali_datetime(dt) -> str:
    if not dt:
        return '—'
    local_dt = timezone.localtime(dt)
    j = jdatetime.datetime.fromgregorian(datetime=local_dt)
    return j.strftime('%Y/%m/%d - %H:%M')


def is_hr_reviewer(user: User) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser or user.is_staff:
        return True
    try:
        from permissions.utils import has_permission

        if has_permission(user, 'personnel_management'):
            return True
    except Exception:
        pass
    return False


def get_user_document_summary(user: User, document: SecurityDocument) -> dict:
    ack = RegulationAcknowledgment.objects.filter(user=user, document=document).first()
    attempts = list(
        RegulationExamAttempt.objects.filter(user=user, document=document).order_by('-submitted_at', '-id')
    )
    best_attempt = max(attempts, key=lambda a: (a.passed, a.score_percent, a.id)) if attempts else None
    latest_attempt = attempts[0] if attempts else None
    passed_attempt = next((a for a in attempts if a.passed), None)
    return {
        'document': document,
        'ack': ack,
        'ack_jalali': to_jalali_datetime(ack.acknowledged_at) if ack else '',
        'attempts': attempts,
        'attempt_count': len(attempts),
        'best_attempt': best_attempt,
        'latest_attempt': latest_attempt,
        'passed_attempt': passed_attempt,
        'passed': passed_attempt is not None,
        'best_score': best_attempt.score_percent if best_attempt else None,
        'question_count': document.questions.filter(is_active=True).count(),
    }


def build_hr_report_rows(
    document: SecurityDocument,
    *,
    search: str = '',
    section_id: str = '',
    status_filter: str = 'all',
) -> tuple[list[dict], dict]:
    """Return filtered compliance rows for active internal users and summary KPIs."""
    users_qs = (
        User.objects.filter(is_active=True)
        .select_related('userprofile', 'userprofile__section', 'userprofile__position')
        .order_by('last_name', 'first_name', 'username')
    )
    if search:
        users_qs = users_qs.filter(
            Q(first_name__icontains=search)
            | Q(last_name__icontains=search)
            | Q(username__icontains=search)
            | Q(userprofile__personnel_code__icontains=search)
            | Q(userprofile__national_code__icontains=search)
        )
    if section_id:
        users_qs = users_qs.filter(userprofile__section_id=section_id)

    users = list(users_qs)
    user_ids = [u.id for u in users]

    acks_by_user = {
        a.user_id: a
        for a in RegulationAcknowledgment.objects.filter(document=document, user_id__in=user_ids)
    }

    attempts_by_user: dict[int, list[RegulationExamAttempt]] = {}
    for attempt in RegulationExamAttempt.objects.filter(document=document, user_id__in=user_ids).order_by(
        '-submitted_at', '-id'
    ):
        attempts_by_user.setdefault(attempt.user_id, []).append(attempt)

    all_rows = []
    ack_count = 0
    attempted_count = 0
    passed_count = 0
    score_sum = 0

    for user in users:
        profile = getattr(user, 'userprofile', None)
        ack = acks_by_user.get(user.id)
        u_attempts = attempts_by_user.get(user.id, [])
        best = max(u_attempts, key=lambda a: (a.passed, a.score_percent, a.id)) if u_attempts else None
        passed = any(a.passed for a in u_attempts)

        if ack:
            ack_count += 1
        if best:
            attempted_count += 1
            score_sum += best.score_percent
        if passed:
            passed_count += 1

        if not ack:
            status_code = 'not_ack'
            status_label = 'رویت نشده'
        elif not best:
            status_code = 'ack_no_exam'
            status_label = 'مطالعه شده - در انتظار آزمون'
        elif passed:
            status_code = 'passed'
            status_label = 'قبول شده'
        else:
            status_code = 'failed'
            status_label = 'نیاز به تلاش مجدد'

        row = {
            'user': user,
            'full_name': (user.get_full_name() or '').strip() or user.username,
            'personnel_code': getattr(profile, 'personnel_code', '') or '—',
            'national_code': getattr(profile, 'national_code', '') or '—',
            'section_name': profile.section.name if profile and profile.section else '—',
            'position_name': profile.position.name if profile and profile.position else '—',
            'ack': ack,
            'ack_jalali': to_jalali_datetime(ack.acknowledged_at) if ack else '—',
            'ack_ip': ack.ip_address if ack else '—',
            'attempt_count': len(u_attempts),
            'best_attempt': best,
            'best_score': best.score_percent if best else None,
            'best_date_jalali': to_jalali_datetime(best.submitted_at) if best else '—',
            'passed': passed,
            'status_code': status_code,
            'status_label': status_label,
        }
        all_rows.append(row)

    total_users = len(users)
    kpis = {
        'total_users': total_users,
        'ack_count': ack_count,
        'not_ack_count': total_users - ack_count,
        'ack_percent': round((ack_count / total_users) * 100) if total_users else 0,
        'attempted_count': attempted_count,
        'passed_count': passed_count,
        'passed_percent': round((passed_count / total_users) * 100) if total_users else 0,
        'avg_score': round(score_sum / attempted_count) if attempted_count else 0,
    }

    if status_filter and status_filter != 'all':
        filtered_rows = [r for r in all_rows if r['status_code'] == status_filter]
    else:
        filtered_rows = all_rows

    return filtered_rows, kpis


def generate_hr_report_excel(document: SecurityDocument, rows: list[dict]) -> BytesIO:
    wb = Workbook()
    ws = wb.active
    ws.title = 'گزارش مقررات حفاظتی'
    ws.views.sheetView[0].rightToLeft = True

    headers = [
        'ردیف',
        'نام و نام خانوادگی',
        'کد پرسنلی',
        'کد ملی',
        'بخش / واحد',
        'وضعیت',
        'تاریخ رویت و تأیید',
        'آی‌پی تأیید',
        'تعداد تلاش آزمون',
        'بالاترین نمره (درصد)',
        'تاریخ ثبت نمره',
        'نام جزوه',
        'شماره نامه مرجع',
    ]

    header_fill = PatternFill(start_color='1E3A8A', end_color='1E3A8A', fill_type='solid')
    header_font = Font(color='FFFFFF', bold=True, size=11)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)

    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center
    ws.row_dimensions[1].height = 28

    for idx, row in enumerate(rows, start=1):
        ws.append([
            idx,
            row['full_name'],
            row['personnel_code'],
            row['national_code'],
            row['section_name'],
            row['status_label'],
            row['ack_jalali'],
            row['ack_ip'],
            row['attempt_count'],
            f"{row['best_score']}%" if row['best_score'] is not None else '—',
            row['best_date_jalali'],
            document.title,
            f"{document.letter_ref} ({document.letter_date})",
        ])

    for row_cells in ws.iter_rows(min_row=2, max_row=len(rows) + 1):
        for cell in row_cells:
            cell.alignment = center

    widths = [8, 28, 16, 16, 24, 24, 22, 18, 14, 18, 22, 34, 24]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output


MIN_READ_SECONDS_BY_SLUG = {
    'general-security-rules': 120,
    'staffing-security-rules': 45,
}
DEFAULT_MIN_READ_SECONDS = 60


def get_min_read_seconds(document) -> int:
    """Return the minimum required reading duration (seconds) before acknowledgment unlocks."""
    return int(MIN_READ_SECONDS_BY_SLUG.get(document.slug, DEFAULT_MIN_READ_SECONDS))
