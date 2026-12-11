"""Marca a matéria para materialização imediata — o lado 'evento' do ADR 0014.

O `post_save` de `MateriaLegislativa` é deliberadamente o ÚNICO ponto de escuta:
todos os caminhos que interessam (protocolo efetivado, texto_original salvo ou
retificado, proposição incorporada, edição pelo CRUD) terminam num save da
matéria. Escutar cada view seria uma lista que envelhece; escutar o modelo é uma
linha que não envelhece.

O receiver só grava a marca (um upsert) — quem converte é o laço do
`materializar_pdfs_para_assinatura`, no tick de prioridade. O request nunca
paga a conversão OnlyOffice (§5.1: a conversão tem UM dono).
"""
import logging

from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from sapl.materia.models import MateriaLegislativa

logger = logging.getLogger(__name__)


@receiver(post_save, sender=MateriaLegislativa,
          dispatch_uid='integracao_hub_marcar_para_materializar')
def marcar_para_materializar(sender, instance, raw=False, **kwargs):
    # A retificação feita pela PRÓPRIA rotina salva a matéria (zera a
    # assinatura, §5.1) — remarcar aqui criaria um ciclo: cada passada
    # alimentaria a fila que ela mesma consome.
    if getattr(instance, '_materializacao_em_curso', False):
        return
    if raw:  # loaddata/fixtures não é evento de negócio
        return
    # Só matéria que a materialização enxerga (mesmo filtro da varredura):
    # protocolada e com texto. As demais entrariam na fila para o tick
    # descartar — ruído puro.
    if not instance.numero_protocolo or not instance.texto_original:
        return
    from sapl.integracao_hub.models import MateriaParaMaterializar
    try:
        MateriaParaMaterializar.objects.update_or_create(
            materia=instance,
            defaults={'marcada_em': timezone.now()})
    except Exception as exc:  # noqa — a marca é aceleração, não requisito:
        # falhar aqui NUNCA pode derrubar o save da matéria; a varredura
        # completa (rede de segurança) materializa no ciclo dela.
        logger.warning(
            'integracao_hub: falha ao marcar matéria %s para materialização '
            '(%s) — a varredura completa cobre', instance.pk, exc)


# ── Aviso de mudança de template de proposição (AB#1613) ────────────────────
#
# Mesma ideia do receiver acima: escutar o modelo, não as telas. O template
# muda por três caminhos — o CRUD da aba "Templates de Documentos", o callback
# do OnlyOffice (que salva o arquivo com save=True) e a exclusão — e os três
# terminam num save ou delete de `DocumentTemplate`.
#
# Quando um template vira padrão, o save() dele desmarca os outros do mesmo tipo
# com update(), que não dispara sinal. Não faz falta: o próprio save que causou
# a troca já registra a mudança no mesmo escopo.

from django.db.models.signals import post_delete, pre_save  # noqa: E402

from sapl.base.models import DocumentTemplate  # noqa: E402


def _escopo(template):
    """Que tipo de proposição este template pode atender.

    Devolve (True, tipo_id) para template de proposição — tipo_id None é o
    genérico — e (False, None) para o resto (matéria, norma...), que não
    interessa à integração.
    """
    if template.tipo_conteudo != 'proposicao':
        return False, None
    if template.content_type_id is None:
        return True, None
    from django.contrib.contenttypes.models import ContentType
    from sapl.materia.models import TipoProposicao
    ct = ContentType.objects.get_for_model(TipoProposicao)
    if template.content_type_id != ct.pk or template.object_id is None:
        return False, None
    return True, template.object_id


def _registrar(template_id, escopos, acao):
    from sapl.integracao_hub.models import MudancaTemplate
    for tipo_id in escopos:
        MudancaTemplate.objects.create(
            template_id=template_id, tipo_proposicao_id=tipo_id, acao=acao)


@receiver(pre_save, sender=DocumentTemplate,
          dispatch_uid='integracao_hub_template_escopo_anterior')
def guardar_escopo_anterior(sender, instance, raw=False, **kwargs):
    # Template que troca de tipo (ou deixa de ser de proposição) afeta também o
    # tipo de onde saiu: sem isso o tipo antigo continuaria apontando para ele.
    instance._escopo_anterior = None
    if raw or not instance.pk:
        return
    try:
        anterior = DocumentTemplate.objects.filter(pk=instance.pk).first()
        if anterior is not None:
            instance._escopo_anterior = _escopo(anterior)
    except Exception as exc:  # noqa
        logger.warning('integracao_hub: escopo anterior do template %s '
                       'indisponível (%s)', instance.pk, exc)


@receiver(post_save, sender=DocumentTemplate,
          dispatch_uid='integracao_hub_template_salvo')
def registrar_template_salvo(sender, instance, raw=False, **kwargs):
    if raw:
        return
    from sapl.integracao_hub.models import MudancaTemplate
    escopos = []
    try:
        for escopo in (getattr(instance, '_escopo_anterior', None),
                       _escopo(instance)):
            if escopo and escopo[0] and escopo[1] not in escopos:
                escopos.append(escopo[1])
        _registrar(instance.pk, escopos, MudancaTemplate.SALVO)
    except Exception as exc:  # noqa — o aviso é da integração; falhar aqui
        # NUNCA pode derrubar o cadastro do template. O hub ainda pode
        # recarregar tudo pela rota de templates.
        logger.warning('integracao_hub: falha ao registrar mudança do '
                       'template %s (%s)', instance.pk, exc)


@receiver(post_delete, sender=DocumentTemplate,
          dispatch_uid='integracao_hub_template_excluido')
def registrar_template_excluido(sender, instance, **kwargs):
    from sapl.integracao_hub.models import MudancaTemplate
    try:
        relevante, tipo_id = _escopo(instance)
        if relevante:
            _registrar(instance.pk, [tipo_id], MudancaTemplate.EXCLUIDO)
    except Exception as exc:  # noqa — mesmo motivo do save
        logger.warning('integracao_hub: falha ao registrar exclusão do '
                       'template %s (%s)', instance.pk, exc)
