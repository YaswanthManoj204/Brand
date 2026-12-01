from django.db import migrations


def update_enterprise_pricing_to_749(apps, schema_editor):
    PlatformPricing = apps.get_model('cards', 'PlatformPricing')
    PlatformPricing.objects.filter(id=1).update(
        enterprise_extra_card_price=749,
        enterprise_5_digital_price=3745,
        enterprise_10_digital_price=7490,
        enterprise_15_digital_price=11235,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('cards', '0013_alter_platformpricing_enterprise_10_digital_price_and_more'),
    ]

    operations = [
        migrations.RunPython(update_enterprise_pricing_to_749, migrations.RunPython.noop),
    ]
