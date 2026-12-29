from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


class SecurityDocument(models.Model):
    AUDIENCE_CHOICES = [
        ('all', 'کلیه کارکنان (شاغل و جدیدالورود)'),
        ('internal', 'کارکنان داخلی'),
        ('staffing', 'کارکنان شرکت‌های تأمین نیروی انسانی و پیمانکاران'),
    ]

    slug = models.SlugField(max_length=100, unique=True, verbose_name='نامک')
    title = models.CharField(max_length=255, verbose_name='عنوان جزوه')
    short_title = models.CharField(max_length=120, blank=True, verbose_name='عنوان کوتاه')
    letter_ref = models.CharField(max_length=50, default='O-1405-7948', verbose_name='شماره نامه مرجع')
    letter_date = models.CharField(max_length=20, default='1405/09/07', verbose_name='تاریخ نامه مرجع')
    description = models.TextField(blank=True, verbose_name='توضیحات')
    audience = models.CharField(max_length=20, choices=AUDIENCE_CHOICES, default='all', verbose_name='مخاطبان')
    is_onboarding_required = models.BooleanField(default=True, verbose_name='الزامی در بدو استخدام')
    pass_score = models.PositiveSmallIntegerField(default=70, verbose_name='حداقل نمره قبولی (درصد)')
    sections_json = models.JSONField(default=list, blank=True, verbose_name='ساختار بخش‌ها و مواد')
    is_active = models.BooleanField(default=True, verbose_name='فعال')
    order = models.PositiveSmallIntegerField(default=1, verbose_name='ترتیب نمایش')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='تاریخ ایجاد')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='تاریخ بروزرسانی')

    class Meta:
        verbose_name = 'جزوه مقررات حفاظتی'
        verbose_name_plural = 'جزوه‌های مقررات حفاظتی'
        ordering = ['order', 'id']

    def __str__(self):
        return self.title

    @property
    def section_count(self):
        return len(self.sections_json or [])

    @property
    def article_count(self):
        total = 0
        for section in self.sections_json or []:
            total += len(section.get('articles') or [])
        return total


class RegulationAcknowledgment(models.Model):
    SOURCE_CHOICES = [
        ('web', 'سامانه وب'),
        ('rubika', 'لینک ربات روبیکا'),
        ('sms', 'لینک پیامکی'),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='security_acknowledgments',
        verbose_name='کاربر',
    )
    document = models.ForeignKey(
        SecurityDocument,
        on_delete=models.CASCADE,
        related_name='acknowledgments',
        verbose_name='جزوه',
    )
    acknowledged_at = models.DateTimeField(default=timezone.now, verbose_name='زمان رویت و تأیید')
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name='آی‌پی')
    user_agent = models.CharField(max_length=500, blank=True, verbose_name='مرورگر / دستگاه')
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='web', verbose_name='منبع')

    # Immutable snapshots for disciplinary committee & HR file
    full_name_snapshot = models.CharField(max_length=200, blank=True, verbose_name='نام و نام خانوادگی')
    personnel_code_snapshot = models.CharField(max_length=32, blank=True, verbose_name='کد پرسنلی')
    national_code_snapshot = models.CharField(max_length=20, blank=True, verbose_name='کد ملی')
    section_name_snapshot = models.CharField(max_length=200, blank=True, verbose_name='بخش / واحد')

    class Meta:
        verbose_name = 'تأییدیه رویت و مطالعه'
        verbose_name_plural = 'تأییدیه‌های رویت و مطالعه'
        unique_together = ('user', 'document')
        ordering = ['-acknowledged_at']

    def __str__(self):
        name = self.full_name_snapshot or self.user.get_full_name() or self.user.username
        return f'{name} - {self.document.short_title or self.document.title}'


class RegulationQuestion(models.Model):
    OPTION_CHOICES = [
        ('a', 'الف'),
        ('b', 'ب'),
        ('c', 'ج'),
        ('d', 'د'),
    ]

    document = models.ForeignKey(
        SecurityDocument,
        on_delete=models.CASCADE,
        related_name='questions',
        verbose_name='جزوه',
    )
    order = models.PositiveSmallIntegerField(default=1, verbose_name='ترتیب')
    article_ref = models.CharField(max_length=80, blank=True, verbose_name='ارجاع ماده')
    text = models.TextField(verbose_name='متن سؤال')
    option_a = models.CharField(max_length=400, verbose_name='گزینه الف')
    option_b = models.CharField(max_length=400, verbose_name='گزینه ب')
    option_c = models.CharField(max_length=400, verbose_name='گزینه ج')
    option_d = models.CharField(max_length=400, verbose_name='گزینه د')
    correct_option = models.CharField(max_length=1, choices=OPTION_CHOICES, verbose_name='پاسخ صحیح')
    explanation = models.TextField(blank=True, verbose_name='توضیح تکمیلی')
    is_active = models.BooleanField(default=True, verbose_name='فعال')

    class Meta:
        verbose_name = 'سؤال آزمون حفاظتی'
        verbose_name_plural = 'سؤالات آزمون حفاظتی'
        ordering = ['order', 'id']

    def __str__(self):
        return f'{self.order}. {self.text[:60]}'

    def options(self):
        return [
            ('a', 'الف', self.option_a),
            ('b', 'ب', self.option_b),
            ('c', 'ج', self.option_c),
            ('d', 'د', self.option_d),
        ]

    def get_option_text(self, key):
        return {
            'a': self.option_a,
            'b': self.option_b,
            'c': self.option_c,
            'd': self.option_d,
        }.get(key, '')


class RegulationExamAttempt(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='security_exam_attempts',
        verbose_name='کاربر',
    )
    document = models.ForeignKey(
        SecurityDocument,
        on_delete=models.CASCADE,
        related_name='exam_attempts',
        verbose_name='جزوه',
    )
    attempt_number = models.PositiveSmallIntegerField(default=1, verbose_name='شماره تلاش')
    started_at = models.DateTimeField(default=timezone.now, verbose_name='زمان شروع')
    submitted_at = models.DateTimeField(null=True, blank=True, verbose_name='زمان ثبت پاسخ')
    total_questions = models.PositiveSmallIntegerField(default=0, verbose_name='تعداد کل سؤالات')
    correct_count = models.PositiveSmallIntegerField(default=0, verbose_name='تعداد پاسخ صحیح')
    score_percent = models.PositiveSmallIntegerField(default=0, verbose_name='نمره (درصد)')
    passed = models.BooleanField(default=False, verbose_name='قبول شده')
    answers_json = models.JSONField(default=list, blank=True, verbose_name='جزئیات پاسخ‌ها')
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name='آی‌پی')
    user_agent = models.CharField(max_length=500, blank=True, verbose_name='مرورگر / دستگاه')

    # Immutable snapshots for HR personnel file
    full_name_snapshot = models.CharField(max_length=200, blank=True, verbose_name='نام و نام خانوادگی')
    personnel_code_snapshot = models.CharField(max_length=32, blank=True, verbose_name='کد پرسنلی')
    national_code_snapshot = models.CharField(max_length=20, blank=True, verbose_name='کد ملی')
    section_name_snapshot = models.CharField(max_length=200, blank=True, verbose_name='بخش / واحد')

    class Meta:
        verbose_name = 'نتیجه آزمون حفاظتی'
        verbose_name_plural = 'نتایج آزمون‌های حفاظتی'
        ordering = ['-submitted_at', '-id']

    def __str__(self):
        name = self.full_name_snapshot or self.user.get_full_name() or self.user.username
        status = 'قبول' if self.passed else 'مردود'
        return f'{name} - {self.document.short_title or self.document.title} ({self.score_percent}% - {status})'
