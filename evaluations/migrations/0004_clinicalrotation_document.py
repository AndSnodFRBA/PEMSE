from django.db import migrations, models
import evaluations.models


class Migration(migrations.Migration):

    dependencies = [
        ('evaluations', '0003_patientcarenarrative'),
    ]

    operations = [
        migrations.AddField(
            model_name='clinicalrotation',
            name='document',
            field=models.FileField(
                blank=True,
                help_text='Optional supporting document (e.g. sign-in sheet, competency form, PDF).',
                null=True,
                upload_to=evaluations.models.clinical_document_path,
            ),
        ),
    ]
