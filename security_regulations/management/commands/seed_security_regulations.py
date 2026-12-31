from django.core.management.base import BaseCommand

from security_regulations.models import RegulationQuestion, SecurityDocument
from security_regulations.seed_data import SEED_DOCUMENTS


class Command(BaseCommand):
    help = 'ایجاد یا به‌روزرسانی جزوه‌های رسمی مقررات حفاظتی (نامه O-1405-7948) و بانک سؤالات آزمون'

    def handle(self, *args, **options):
        for doc_data in SEED_DOCUMENTS:
            questions = doc_data['questions']
            defaults = {k: v for k, v in doc_data.items() if k not in ('slug', 'questions')}
            doc, created = SecurityDocument.objects.update_or_create(
                slug=doc_data['slug'],
                defaults=defaults,
            )
            action = 'ایجاد' if created else 'به‌روزرسانی'
            self.stdout.write(self.style.SUCCESS(f'{action} جزوه: {doc.title} ({doc.article_count} ماده)'))

            q_created_total = 0
            q_updated_total = 0
            valid_orders = []
            for q_data in questions:
                valid_orders.append(q_data['order'])
                q_defaults = {k: v for k, v in q_data.items() if k != 'order'}
                q_defaults['is_active'] = True
                _, q_created = RegulationQuestion.objects.update_or_create(
                    document=doc,
                    order=q_data['order'],
                    defaults=q_defaults,
                )
                if q_created:
                    q_created_total += 1
                else:
                    q_updated_total += 1
            RegulationQuestion.objects.filter(document=doc).exclude(order__in=valid_orders).update(is_active=False)
            self.stdout.write(
                f'  سؤالات آزمون: {q_created_total} ایجاد شد، {q_updated_total} به‌روزرسانی شد.'
            )
