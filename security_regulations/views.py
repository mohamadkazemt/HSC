import random
import time

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.models import Section

from .models import (
    RegulationAcknowledgment,
    RegulationExamAttempt,
    SecurityDocument,
)
from .services import (
    build_hr_report_rows,
    generate_hr_report_excel,
    get_client_ip,
    get_min_read_seconds,
    get_user_agent,
    get_user_document_summary,
    get_user_snapshot,
    is_hr_reviewer,
    to_jalali_datetime,
)


@login_required
def regulation_list(request):
    documents = list(SecurityDocument.objects.filter(is_active=True).order_by('order', 'id'))
    summaries = [get_user_document_summary(request.user, doc) for doc in documents]
    can_review_report = is_hr_reviewer(request.user)
    return render(
        request,
        'security_regulations/list.html',
        {
            'summaries': summaries,
            'can_review_report': can_review_report,
            'letter_ref': 'O-1405-7948',
            'letter_date': '1405/09/07',
        },
    )


@login_required
def regulation_detail(request, slug):
    document = get_object_or_404(SecurityDocument, slug=slug, is_active=True)
    summary = get_user_document_summary(request.user, document)
    source = request.GET.get('src', 'web')
    if source not in ('web', 'rubika', 'sms'):
        source = 'web'

    min_read_seconds = get_min_read_seconds(document)
    remaining_read_seconds = 0
    if not summary.get('ack'):
        session_key = f'sec_reg_read_start:{document.slug}'
        started_at = request.session.get(session_key)
        now_ts = time.time()
        if not started_at:
            started_at = now_ts
            request.session[session_key] = started_at
        elapsed = max(0, int(now_ts - float(started_at)))
        remaining_read_seconds = max(0, min_read_seconds - elapsed)

    return render(
        request,
        'security_regulations/detail.html',
        {
            'document': document,
            'summary': summary,
            'source': source,
            'min_read_seconds': min_read_seconds,
            'remaining_read_seconds': remaining_read_seconds,
        },
    )


@login_required
@require_POST
def regulation_acknowledge(request, slug):
    document = get_object_or_404(SecurityDocument, slug=slug, is_active=True)

    existing = RegulationAcknowledgment.objects.filter(user=request.user, document=document).first()
    if existing is None:
        min_read_seconds = get_min_read_seconds(document)
        session_key = f'sec_reg_read_start:{document.slug}'
        started_at = request.session.get(session_key)
        elapsed = (time.time() - float(started_at)) if started_at else 0
        if elapsed < max(0, min_read_seconds - 2):
            remaining = max(1, int(min_read_seconds - elapsed))
            messages.warning(
                request,
                f'لطفاً ابتدا حداقل زمان مطالعه را تکمیل کنید (زمان باقی‌مانده: {remaining} ثانیه). پس از آن دکمه تأیید رویت فعال می‌شود.',
            )
            return redirect('security_regulations:detail', slug=document.slug)

    if request.POST.get('confirm_read') != '1':
        messages.error(request, 'لطفاً تیک تأیید مطالعه و آگاهی از مفاد جزوه را فعال کنید.')
        return redirect('security_regulations:detail', slug=document.slug)

    source = request.POST.get('source', 'web')
    if source not in ('web', 'rubika', 'sms'):
        source = 'web'

    snapshot = get_user_snapshot(request.user)
    ack, created = RegulationAcknowledgment.objects.get_or_create(
        user=request.user,
        document=document,
        defaults={
            'acknowledged_at': timezone.now(),
            'ip_address': get_client_ip(request),
            'user_agent': get_user_agent(request),
            'source': source,
            **snapshot,
        },
    )
    request.session.pop(f'sec_reg_read_start:{document.slug}', None)
    if created:
        messages.success(
            request,
            'مراتب رویت و مطالعه شما با موفقیت در پرونده ثبت و مستندسازی شد. اکنون می‌توانید در آزمون شرکت کنید.',
        )
    else:
        messages.info(request, 'تأییدیه مطالعه این جزوه پیش‌تر برای شما ثبت شده است.')

    next_action = request.POST.get('next_action', '')
    if next_action == 'exam':
        return redirect('security_regulations:exam', slug=document.slug)
    return redirect('security_regulations:detail', slug=document.slug)


@login_required
def regulation_exam(request, slug):
    document = get_object_or_404(SecurityDocument, slug=slug, is_active=True)
    ack = RegulationAcknowledgment.objects.filter(user=request.user, document=document).first()
    if ack is None:
        messages.warning(
            request,
            'پیش از شروع آزمون، لازم است ابتدا جزوه را مطالعه و تأییدیه الکترونیکی رویت آن را ثبت نمایید.',
        )
        return redirect('security_regulations:detail', slug=document.slug)

    all_questions = list(document.questions.filter(is_active=True).order_by('order', 'id'))
    if not all_questions:
        messages.warning(request, 'هنوز سؤالی برای آزمون این جزوه تعریف نشده است.')
        return redirect('security_regulations:detail', slug=document.slug)

    q_by_id = {q.id: q for q in all_questions}
    order_key = f'sec_reg_exam_order:{document.slug}'

    if request.method == 'POST':
        saved_order = request.session.get(order_key) or []
        questions = [q_by_id[qid] for qid in saved_order if qid in q_by_id]
        if len(questions) != len(all_questions):
            questions = all_questions

        unanswered = []
        detailed_answers = []
        correct_count = 0

        for idx, q in enumerate(questions, start=1):
            selected = (request.POST.get(f'q_{q.id}') or '').strip().lower()
            if selected not in ('a', 'b', 'c', 'd'):
                unanswered.append(idx)
                continue
            is_correct = selected == q.correct_option
            if is_correct:
                correct_count += 1
            detailed_answers.append({
                'question_id': q.id,
                'order': idx,
                'article_ref': q.article_ref,
                'text': q.text,
                'selected': selected,
                'selected_label': q.get_option_text(selected),
                'correct': q.correct_option,
                'correct_label': q.get_option_text(q.correct_option),
                'is_correct': is_correct,
                'explanation': q.explanation,
            })

        if unanswered:
            messages.error(
                request,
                f'لطفاً به تمام سؤالات پاسخ دهید. سؤالات بی‌پاسخ: {", ".join(str(n) for n in unanswered)}',
            )
            return render(
                request,
                'security_regulations/exam.html',
                {
                    'document': document,
                    'questions': questions,
                    'submitted_values': {
                        str(q.id): (request.POST.get(f'q_{q.id}') or '') for q in questions
                    },
                },
            )

        total_q = len(questions)
        score_percent = round((correct_count / total_q) * 100) if total_q else 0
        passed = score_percent >= document.pass_score
        attempt_number = (
            RegulationExamAttempt.objects.filter(user=request.user, document=document).count() + 1
        )
        snapshot = get_user_snapshot(request.user)
        now_ts = timezone.now()

        attempt = RegulationExamAttempt.objects.create(
            user=request.user,
            document=document,
            attempt_number=attempt_number,
            started_at=now_ts,
            submitted_at=now_ts,
            total_questions=total_q,
            correct_count=correct_count,
            score_percent=score_percent,
            passed=passed,
            answers_json=detailed_answers,
            ip_address=get_client_ip(request),
            user_agent=get_user_agent(request),
            **snapshot,
        )
        request.session.pop(order_key, None)
        if passed:
            messages.success(
                request,
                f'تبریک! شما با نمره {score_percent}% در آزمون قبول شدید و نتیجه در پرونده خدمتی شما ثبت شد.',
            )
        else:
            messages.warning(
                request,
                f'نمره شما {score_percent}% است (حداقل نمره قبولی {document.pass_score}%). می‌توانید مجدداً در آزمون شرکت کنید.',
            )
        return redirect('security_regulations:exam_result', attempt_id=attempt.id)

    questions = list(all_questions)
    random.shuffle(questions)
    request.session[order_key] = [q.id for q in questions]
    return render(
        request,
        'security_regulations/exam.html',
        {
            'document': document,
            'questions': questions,
            'ack': ack,
            'ack_jalali': to_jalali_datetime(ack.acknowledged_at),
            'submitted_values': {},
        },
    )


@login_required
def exam_result(request, attempt_id):
    attempt = get_object_or_404(
        RegulationExamAttempt.objects.select_related('document', 'user'),
        pk=attempt_id,
    )
    if attempt.user_id != request.user.id and not is_hr_reviewer(request.user):
        raise PermissionDenied

    return render(
        request,
        'security_regulations/result.html',
        {
            'attempt': attempt,
            'document': attempt.document,
            'submitted_jalali': to_jalali_datetime(attempt.submitted_at),
            'can_review_report': is_hr_reviewer(request.user),
        },
    )


@login_required
def certificate_view(request, slug, user_id):
    if request.user.id != user_id and not is_hr_reviewer(request.user):
        raise PermissionDenied

    document = get_object_or_404(SecurityDocument, slug=slug, is_active=True)
    target_user = get_object_or_404(User, pk=user_id)
    summary = get_user_document_summary(target_user, document)
    snapshot = get_user_snapshot(target_user)
    best_attempt = summary['best_attempt']

    return render(
        request,
        'security_regulations/certificate.html',
        {
            'document': document,
            'target_user': target_user,
            'snapshot': snapshot,
            'summary': summary,
            'best_attempt': best_attempt,
            'best_date_jalali': to_jalali_datetime(best_attempt.submitted_at) if best_attempt else '—',
            'generated_jalali': to_jalali_datetime(timezone.now()),
        },
    )


@login_required
def hr_report(request):
    if not is_hr_reviewer(request.user):
        raise PermissionDenied

    documents = list(SecurityDocument.objects.filter(is_active=True).order_by('order', 'id'))
    if not documents:
        return render(
            request,
            'security_regulations/hr_report.html',
            {'documents': [], 'selected_doc': None, 'page_obj': None, 'kpis': {}},
        )

    doc_slug = request.GET.get('doc') or documents[0].slug
    selected_doc = next((d for d in documents if d.slug == doc_slug), documents[0])
    search = (request.GET.get('q') or '').strip()
    section_id = (request.GET.get('section') or '').strip()
    status_filter = (request.GET.get('status') or 'all').strip()

    rows, kpis = build_hr_report_rows(
        selected_doc,
        search=search,
        section_id=section_id,
        status_filter=status_filter,
    )
    paginator = Paginator(rows, 25)
    page_obj = paginator.get_page(request.GET.get('page'))
    sections = Section.objects.all().order_by('name')

    return render(
        request,
        'security_regulations/hr_report.html',
        {
            'documents': documents,
            'selected_doc': selected_doc,
            'search': search,
            'section_id': section_id,
            'status_filter': status_filter,
            'sections': sections,
            'kpis': kpis,
            'page_obj': page_obj,
        },
    )


@login_required
def hr_report_export(request):
    if not is_hr_reviewer(request.user):
        raise PermissionDenied

    documents = list(SecurityDocument.objects.filter(is_active=True).order_by('order', 'id'))
    if not documents:
        return HttpResponse('هیچ جزوه‌ای یافت نشد.', status=404)

    doc_slug = request.GET.get('doc') or documents[0].slug
    selected_doc = next((d for d in documents if d.slug == doc_slug), documents[0])
    search = (request.GET.get('q') or '').strip()
    section_id = (request.GET.get('section') or '').strip()
    status_filter = (request.GET.get('status') or 'all').strip()

    rows, _ = build_hr_report_rows(
        selected_doc,
        search=search,
        section_id=section_id,
        status_filter=status_filter,
    )
    excel_io = generate_hr_report_excel(selected_doc, rows)
    filename = f'security_regulations_{selected_doc.slug}.xlsx'
    response = HttpResponse(
        excel_io.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response
