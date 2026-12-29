from django.contrib import admin

from .models import (
    RegulationAcknowledgment,
    RegulationExamAttempt,
    RegulationQuestion,
    SecurityDocument,
)


class RegulationQuestionInline(admin.TabularInline):
    model = RegulationQuestion
    extra = 0
    fields = ('order', 'article_ref', 'text', 'correct_option', 'is_active')


@admin.register(SecurityDocument)
class SecurityDocumentAdmin(admin.ModelAdmin):
    list_display = ('title', 'audience', 'letter_ref', 'pass_score', 'is_onboarding_required', 'is_active', 'order')
    list_filter = ('audience', 'is_active', 'is_onboarding_required')
    search_fields = ('title', 'slug', 'letter_ref')
    prepopulated_fields = {'slug': ('short_title',)}
    inlines = [RegulationQuestionInline]


@admin.register(RegulationQuestion)
class RegulationQuestionAdmin(admin.ModelAdmin):
    list_display = ('order', 'document', 'article_ref', 'short_text', 'correct_option', 'is_active')
    list_filter = ('document', 'is_active', 'correct_option')
    search_fields = ('text', 'article_ref')
    ordering = ('document', 'order')

    def short_text(self, obj):
        return obj.text[:80]

    short_text.short_description = 'متن سؤال'


@admin.register(RegulationAcknowledgment)
class RegulationAcknowledgmentAdmin(admin.ModelAdmin):
    list_display = ('full_name_snapshot', 'personnel_code_snapshot', 'document', 'source', 'acknowledged_at', 'ip_address')
    list_filter = ('document', 'source')
    search_fields = ('full_name_snapshot', 'personnel_code_snapshot', 'national_code_snapshot', 'user__username')
    readonly_fields = ('acknowledged_at', 'ip_address', 'user_agent')


@admin.register(RegulationExamAttempt)
class RegulationExamAttemptAdmin(admin.ModelAdmin):
    list_display = (
        'full_name_snapshot',
        'personnel_code_snapshot',
        'document',
        'attempt_number',
        'correct_count',
        'total_questions',
        'score_percent',
        'passed',
        'submitted_at',
    )
    list_filter = ('document', 'passed')
    search_fields = ('full_name_snapshot', 'personnel_code_snapshot', 'national_code_snapshot', 'user__username')
    readonly_fields = ('started_at', 'submitted_at', 'ip_address', 'user_agent', 'answers_json')
