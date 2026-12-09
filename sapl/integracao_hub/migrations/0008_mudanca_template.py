from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('integracao_hub', '0007_batimento_laco'),
    ]

    operations = [
        migrations.CreateModel(
            name='MudancaTemplate',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('registrada_em', models.DateTimeField(auto_now_add=True, verbose_name='Registrada em')),
                ('template_id', models.PositiveIntegerField(verbose_name='Template')),
                ('tipo_proposicao_id', models.PositiveIntegerField(blank=True, null=True, verbose_name='Tipo de proposição (vazio = genérico)')),
                ('acao', models.CharField(choices=[('salvo', 'Salvo'), ('excluido', 'Excluído')], max_length=10, verbose_name='Ação')),
            ],
            options={
                'verbose_name': 'Mudança de Template de Proposição',
                'verbose_name_plural': 'Mudanças de Template de Proposição',
                'ordering': ('id',),
            },
        ),
        migrations.AddIndex(
            model_name='mudancatemplate',
            index=models.Index(fields=['tipo_proposicao_id', 'id'], name='integracao__tipo_pr_fe0a1b_idx'),
        ),
    ]
