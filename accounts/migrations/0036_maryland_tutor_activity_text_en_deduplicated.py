from django.db import migrations

OLD = "provided language exchange service, and provided a total of {hours} hours of language exchange services."
NEW = "provided a total of {hours} hours of language exchange service."


def apply_text(apps, schema_editor):
    # 2026-12-24(使用者要求):系主任版英文「provided language exchange service, and provided a total of …」
    # 語意重複,改為單一子句。只在仍是原文案時才更新,避免覆蓋管理員後來自行修改的內容。
    PartnerProgram = apps.get_model("accounts", "PartnerProgram")
    PartnerProgram.objects.filter(code="MARYLAND", tutor_certificate_activity_text_en=OLD).update(
        tutor_certificate_activity_text_en=NEW
    )


def revert_text(apps, schema_editor):
    PartnerProgram = apps.get_model("accounts", "PartnerProgram")
    PartnerProgram.objects.filter(code="MARYLAND", tutor_certificate_activity_text_en=NEW).update(
        tutor_certificate_activity_text_en=OLD
    )


class Migration(migrations.Migration):
    dependencies = [("accounts", "0035_certificate_texts_department_approved")]
    operations = [migrations.RunPython(apply_text, revert_text)]
