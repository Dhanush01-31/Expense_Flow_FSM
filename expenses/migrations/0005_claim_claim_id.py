from django.db import migrations, models


def backfill_claim_ids(apps, schema_editor):
    """Populate unique claim_id values for any existing Claim rows."""
    Claim = apps.get_model('expenses', 'Claim')
    used_ids = set(
        Claim.objects.exclude(claim_id__isnull=True)
        .exclude(claim_id='')
        .values_list('claim_id', flat=True)
    )
    to_update = []
    for claim in Claim.objects.filter(models.Q(claim_id__isnull=True) | models.Q(claim_id='')).order_by('pk'):
        candidate = f'CLM-{claim.pk}'
        suffix = 1
        while candidate in used_ids:
            candidate = f'CLM-{claim.pk}-{suffix}'
            suffix += 1
        used_ids.add(candidate)
        claim.claim_id = candidate
        to_update.append(claim)
    if to_update:
        Claim.objects.bulk_update(to_update, ['claim_id'], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0004_bulkuploadlog'),
    ]

    operations = [
        migrations.AddField(
            model_name='claim',
            name='claim_id',
            field=models.CharField(max_length=50, null=True),
        ),
        migrations.RunPython(backfill_claim_ids, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='claim',
            name='claim_id',
            field=models.CharField(max_length=50, unique=True),
        ),
    ]
