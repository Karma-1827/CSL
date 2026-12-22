from django.db import migrations

LEARNING_EN = "and completed a total of {hours} hours of Mandarin learning."
EXCHANGE_EN = "provided language exchange service, and provided a total of {hours} hours of language exchange services."

# 系主任確認的中英文版證明文案(2026-12)。英文活動描述中的 {hours} 由 build_hours_pdf() 以粗體時數取代。
TEXTS = {
    "NTNU": {
        "tutee_certificate_title_zh": "華語學習證明",
        "tutee_certificate_title_en": "Certificate of Mandarin Learning",
        "tutee_certificate_plan_name": "外籍生華語輔導計畫",
        "tutee_certificate_plan_name_en": "NTNU International Student Mandarin Tutoring Program",
        "tutee_certificate_activity_text": "完成華語學習",
        "tutee_certificate_activity_text_en": LEARNING_EN,
        "tutor_certificate_title_zh": "實習證明",
        "tutor_certificate_title_en": "Certificate of Mandarin Tutoring Practicum",
    },
    "MARYLAND": {
        "tutee_certificate_title_zh": "華語學習證明",
        "tutee_certificate_title_en": "Certificate of Mandarin Learning",
        "tutee_certificate_plan_name": "華語語言交換計畫",
        "tutee_certificate_plan_name_en": "Mandarin Language Exchange Program",
        "tutee_certificate_activity_text": "完成華語學習",
        "tutee_certificate_activity_text_en": LEARNING_EN,
        "tutor_certificate_title_zh": "語言交換服務證明",
        "tutor_certificate_title_en": "Certificate of Language Exchange Service",
        "tutor_certificate_plan_name": "華語語言交換計畫",
        "tutor_certificate_plan_name_en": "Mandarin Language Exchange Program",
        "tutor_certificate_activity_text": "提供語言交換服務",
        "tutor_certificate_activity_text_en": EXCHANGE_EN,
    },
}


def apply_texts(apps, schema_editor):
    PartnerProgram = apps.get_model("accounts", "PartnerProgram")
    for code, values in TEXTS.items():
        PartnerProgram.objects.filter(code=code).update(**values)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0034_dashboardreadstate_more_sections")]
    operations = [migrations.RunPython(apply_texts, migrations.RunPython.noop)]
