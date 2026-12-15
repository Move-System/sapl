import logging
import hashlib
import mimetypes
import os
import re
import uuid

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.http import FileResponse, Http404

from sapl.base.models import AppConfig as BaseAppConfig, Autor
from sapl.materia.forms import ProposicaoForm
from sapl.materia.models import (MateriaLegislativa, Proposicao,
                                 Tramitacao)
from sapl.utils import (gerar_hash_arquivo, get_client_ip,
                        restringe_tipos_de_arquivo_txt, validar_arquivo)

from .models import (AnexoProposicao, AssinaturaRecebida,
                     DocumentoParaAssinatura, DocumentoRecebido,
                     EventoRecebido)
from .serializacao import (_url_absoluta,
                           resolver_titular,
                           serializar_materia_assinada,
                           serializar_pendencia,
                           serializar_proposicao,
                           serializar_tramitacao)

LIMITE_PADRAO = 100
LIMITE_MAXIMO = 500


class PodeIntegrar(BasePermission):
    """Usuário de integração dedicado, com a permissão própria do app (spec §3/§6)."""

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.has_perm('integracao_hub.pode_integrar'))


class ThrottleIntegracao(UserRateThrottle):
    # Auto-contido no app para manter o toque no core em duas linhas (spec §1).
    scope = 'integracao_hub'
    rate = '300/min'


class IntegracaoHubView(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (PodeIntegrar,)
    throttle_classes = (ThrottleIntegracao,)


class RecepcaoProposicaoView(IntegracaoHubView):
    """Componente A da spec: recepção de proposição SAPL-nativa vinda do hub.

    Regra de negócio pelo caminho oficial: a criação passa pelo ProposicaoForm,
    com o autor fixado na instância antes do save() — o form numera a proposição
    pela sequência do autor. A proposição nasce RASCUNHO (data_envio nula); o
    envio ao protocolo acontece pelo fluxo nativo, quando o autor decidir.
    """

    logger = logging.getLogger(__name__)
    parser_classes = (MultiPartParser, FormParser)

    def post(self, request, *args, **kwargs):
        try:
            chave = uuid.UUID(str(request.data.get('chave_idempotencia', '')))
        except ValueError:
            return self._erro('chave_idempotencia ausente ou não é um UUID')

        recebido = EventoRecebido.objects.filter(
            chave_idempotencia=chave).first()
        if recebido:
            self.logger.info(
                'integracao_hub: evento %s reentregue — devolvendo proposição '
                'existente %s', chave, recebido.proposicao_id)
            return Response({'proposicao_id': recebido.proposicao_id},
                            status=status.HTTP_200_OK)

        autor = Autor.objects.filter(pk=request.data.get('autor')).first()
        if autor is None:
            return self._erro(
                'autor %s inexistente no SAPL — conferir o mapa de identidade '
                'no hub' % request.data.get('autor'))

        # Anexos do app são GERAIS (foto, vídeo — evidência da demanda), não o texto
        # oficial (decisão do arquiteto, 17/08/2026). O texto_original continua sendo do
        # fluxo próprio do SAPL; o que chega aqui vira AnexoProposicao, só gravação por ora.
        arquivos = request.FILES.getlist('arquivos')

        form = ProposicaoForm(data=self._dados_do_form(request))
        form.instance.autor = autor

        if not form.is_valid():
            return self._erro('proposição inválida', erros=form.errors)

        try:
            with transaction.atomic():
                proposicao = form.save()
                EventoRecebido.objects.create(
                    chave_idempotencia=chave, proposicao=proposicao)
                for arquivo in arquivos:
                    self._gravar_anexo(proposicao, arquivo)
        except IntegrityError:
            # Entrega concorrente do mesmo evento: quem perdeu a corrida
            # devolve a proposição de quem ganhou.
            recebido = EventoRecebido.objects.filter(
                chave_idempotencia=chave).first()
            if recebido is None:
                raise
            return Response({'proposicao_id': recebido.proposicao_id},
                            status=status.HTTP_200_OK)

        self.logger.info(
            'integracao_hub: evento %s criou a proposição %s (autor %s)',
            chave, proposicao.pk, autor.pk)
        return Response({'proposicao_id': proposicao.pk},
                        status=status.HTTP_201_CREATED)

    def _dados_do_form(self, request):
        observacao = ''
        if request.data.get('texto'):
            observacao = request.data['texto']
        if request.data.get('justificativa'):
            observacao += '\n\nJustificativa: %s' % \
                request.data['justificativa']
        return {
            'tipo': request.data.get('tipo'),
            'descricao': request.data.get('ementa'),
            'observacao': observacao.strip(),
            # Sem 'D': anexo geral não é texto digital da proposição — o documento
            # oficial nasce no fluxo do SAPL (Editar Documento / template).
            'tipo_texto': '',
            'user': request.user.pk,
            'ip': get_client_ip(request),
            'ultima_edicao': timezone.now(),
        }

    def _gravar_anexo(self, proposicao, arquivo):
        conteudo = arquivo.read()
        arquivo.seek(0)
        AnexoProposicao.objects.create(
            proposicao=proposicao,
            arquivo=arquivo,
            nome_original=arquivo.name or 'sem-nome',
            mime=getattr(arquivo, 'content_type', '') or '',
            tamanho_bytes=len(conteudo),
            hash_sha256=hashlib.sha256(conteudo).hexdigest())

    def _erro(self, detalhe, erros=None):
        corpo = {'detalhe': detalhe}
        if erros is not None:
            corpo['erros'] = erros
        return Response(corpo, status=status.HTTP_422_UNPROCESSABLE_ENTITY)


HASH_SHA256 = re.compile(r'^[a-f0-9]{64}$')


def _sha256_do_arquivo(arquivo):
    sha = hashlib.sha256()
    for bloco in arquivo.chunks():
        sha.update(bloco)
    arquivo.seek(0)
    return sha.hexdigest()


class RecepcaoDocumentoView(IntegracaoHubView):
    """Recebe no rascunho o documento montado pelo app (AB#1619, spec do SAPL §10.1).

    Grava o arquivo como texto original da proposição, fazendo o mesmo que o
    ProposicaoForm faz quando a tela troca o arquivo (tipo_texto 'D'), sem passar
    pelo form inteiro: o _salvar_coautores dele apagaria os coautores, que a
    integração não conhece. Nenhum arquivo do core muda; o core só é importado.

    A ordem das checagens é a da spec: a versão atrasada responde 200 antes de
    olhar o estado, para nunca virar recusa no app. A proposição fica travada
    (select_for_update) do começo ao fim, e duas versões entregues ao mesmo
    tempo não se atropelam.
    """

    logger = logging.getLogger(__name__)
    parser_classes = (MultiPartParser, FormParser)

    # Mesmas mensagens do botão Enviar da tela (ProposicaoCrud.DetailView.get):
    # a regra é uma só para a tela e para a integração.
    MSG_JA_RECEBIDA = 'Proposição já foi enviada e recebida.'
    MSG_JA_ENVIADA = 'Proposição já foi enviada.'

    def post(self, request, proposicao_id, *args, **kwargs):
        pedido, problema = self._ler_pedido(request)
        if problema:
            return self._erro(problema)

        try:
            with transaction.atomic():
                return self._receber(request, proposicao_id, pedido)
        except IntegrityError:
            # Mesma chave ou mesma versão gravada por uma entrega concorrente:
            # quem perdeu a corrida devolve o que quem ganhou gravou.
            documento = DocumentoRecebido.objects.filter(
                chave_idempotencia=pedido['chave']).first()
            if documento is None:
                raise
            return Response(self._corpo(documento), status=status.HTTP_200_OK)

    def _ler_pedido(self, request):
        try:
            chave = uuid.UUID(str(request.data.get('chave_idempotencia', '')))
        except ValueError:
            return None, 'chave_idempotencia ausente ou não é um UUID'
        try:
            versao = int(request.data.get('versao', ''))
        except (TypeError, ValueError):
            versao = 0
        if versao < 1:
            return None, 'versao ausente ou menor que 1'
        hash_sha256 = str(request.data.get('hash_sha256', ''))
        if not HASH_SHA256.match(hash_sha256):
            return None, 'hash_sha256 ausente ou não é um sha256 em hexadecimal'
        try:
            autor_id = int(request.data.get('autor', ''))
        except (TypeError, ValueError):
            return None, 'autor ausente ou não é um id'
        arquivo = request.FILES.get('arquivo')
        if arquivo is None:
            return None, 'arquivo ausente'
        return {'chave': chave, 'versao': versao, 'hash_sha256': hash_sha256,
                'autor_id': autor_id, 'arquivo': arquivo}, None

    def _receber(self, request, proposicao_id, pedido):
        proposicao = Proposicao.objects.select_for_update().filter(
            pk=proposicao_id).first()
        if proposicao is None:
            return Response(
                {'detalhe': 'proposição %s inexistente no SAPL' % proposicao_id},
                status=status.HTTP_404_NOT_FOUND)

        repetido = DocumentoRecebido.objects.filter(
            chave_idempotencia=pedido['chave']).first()
        if repetido:
            return Response(self._corpo(repetido), status=status.HTTP_200_OK)

        ultimo = proposicao.documentos_do_app.order_by('-versao').first()
        if ultimo and pedido['versao'] <= ultimo.versao:
            self.logger.info(
                'integracao_hub: documento v%s da proposição %s chegou depois '
                'da v%s — sem efeito', pedido['versao'], proposicao.pk,
                ultimo.versao)
            return Response(self._corpo(ultimo), status=status.HTTP_200_OK)

        if proposicao.autor_id != pedido['autor_id']:
            return self._erro(
                'autor %s não é o autor da proposição %s — conferir o mapa de '
                'identidade no hub' % (pedido['autor_id'], proposicao.pk))

        if proposicao.data_envio:
            return self._recusa(
                proposicao,
                'ja_recebida' if proposicao.data_recebimento else 'ja_enviada',
                self.MSG_JA_RECEBIDA if proposicao.data_recebimento
                else self.MSG_JA_ENVIADA)

        arquivo = pedido['arquivo']
        if _sha256_do_arquivo(arquivo) != pedido['hash_sha256']:
            return self._erro('arquivo não corresponde ao hash_sha256 informado')
        try:
            validar_arquivo(arquivo, 'Texto Original')
            restringe_tipos_de_arquivo_txt(arquivo)
        except ValidationError as erro:
            return self._erro('arquivo recusado: %s' % '; '.join(erro.messages))
        finally:
            arquivo.seek(0)

        documento = self._gravar(request, proposicao, ultimo, pedido)
        return Response(self._corpo(documento),
                        status=status.HTTP_201_CREATED)

    def _gravar(self, request, proposicao, ultimo, pedido):
        texto_anterior = self._guardar_texto_editado_na_tela(proposicao, ultimo)

        arquivo_antigo = proposicao.texto_original.name
        proposicao.texto_articulado.all().delete()  # como o form no caminho 'D'
        proposicao.texto_original.save(
            self._nome_que_nao_sobrescreve(proposicao, pedido),
            pedido['arquivo'], save=False)
        if arquivo_antigo and arquivo_antigo != proposicao.texto_original.name:
            storage = proposicao.texto_original.storage
            transaction.on_commit(lambda: storage.delete(arquivo_antigo))

        # O código do recibo, como o form: sem ele o "Receber Proposição" do
        # protocolo não encontra a proposição pelo código.
        if BaseAppConfig.attr('receber_recibo_proposicao'):
            proposicao.hash_code = ''
        else:
            proposicao.hash_code = gerar_hash_arquivo(
                proposicao.texto_original.path, str(proposicao.pk))
        proposicao.user = request.user
        proposicao.ip = get_client_ip(request)
        proposicao.ultima_edicao = timezone.now()
        proposicao.save()

        documento = DocumentoRecebido.objects.create(
            proposicao=proposicao,
            chave_idempotencia=pedido['chave'],
            versao=pedido['versao'],
            hash_sha256=pedido['hash_sha256'],
            texto_anterior=texto_anterior)
        self.logger.info(
            'integracao_hub: documento v%s gravado na proposição %s (hash %s, '
            'texto anterior guardado: %s)', documento.versao, proposicao.pk,
            documento.hash_sha256, texto_anterior is not None)
        return documento

    def _nome_que_nao_sobrescreve(self, proposicao, pedido):
        """O nome do arquivo novo, nunca igual ao do texto que está gravado.

        O campo usa OverwriteStorage, que apaga na hora o arquivo de mesmo
        nome, fora da transação. Se algo falhasse depois da gravação, o banco
        voltaria apontando para o nome antigo, mas com os bytes da versão
        nova, e o texto anterior estaria perdido. Com nome diferente, o
        antigo só sai do disco no commit (on_commit em _gravar).
        """
        nome = os.path.basename(pedido['arquivo'].name)
        campo = proposicao.texto_original
        if campo.name and campo.field.generate_filename(
                proposicao, nome) == campo.name:
            raiz, extensao = os.path.splitext(nome)
            nome = '%s-v%s%s' % (raiz, pedido['versao'], extensao)
        return nome

    def _guardar_texto_editado_na_tela(self, proposicao, ultimo):
        """Texto trocado pela tela depois da última versão do app vira anexo.

        Decisão do Kemuel (11/12/2026, spec §10.1): a versão do app substitui,
        como a tela permite, e o que o gabinete fez não se perde. O campo usa
        OverwriteStorage: sem esta cópia, o arquivo anterior some.
        """
        conteudo = self._bytes_do_texto_original(proposicao)
        if conteudo is None:
            return None
        hash_atual = hashlib.sha256(conteudo).hexdigest()
        if ultimo and ultimo.hash_sha256 == hash_atual:
            return None  # é a própria versão anterior do app: o app já a tem
        extensao = os.path.splitext(proposicao.texto_original.name)[1]
        nome = 'texto-anterior-%s%s' % (
            timezone.localtime().strftime('%Y%m%d-%H%M'), extensao)
        return AnexoProposicao.objects.create(
            proposicao=proposicao,
            arquivo=ContentFile(conteudo, name=nome),
            nome_original=nome,
            mime=mimetypes.guess_type(nome)[0] or '',
            tamanho_bytes=len(conteudo),
            hash_sha256=hash_atual)

    def _bytes_do_texto_original(self, proposicao):
        if not proposicao.texto_original:
            return None
        try:
            with proposicao.texto_original.open('rb') as arquivo:
                return arquivo.read()
        except OSError:
            # Registro aponta para arquivo que não está no disco: não há o que
            # guardar, e isso não pode travar a versão nova.
            self.logger.warning(
                'integracao_hub: texto original da proposição %s não está no '
                'disco (%s)', proposicao.pk, proposicao.texto_original.name)
            return None

    def _recusa(self, proposicao, codigo, mensagem):
        conteudo = self._bytes_do_texto_original(proposicao)
        return Response(
            {'codigo': codigo, 'mensagem': mensagem,
             'hash_atual': hashlib.sha256(conteudo).hexdigest()
             if conteudo is not None else None},
            status=status.HTTP_409_CONFLICT)

    def _corpo(self, documento):
        return {'proposicao_id': documento.proposicao_id,
                'versao': documento.versao,
                'hash_sha256': documento.hash_sha256,
                'texto_anterior_guardado': documento.texto_anterior_id is not None}

    def _erro(self, detalhe):
        return Response({'detalhe': detalhe},
                        status=status.HTTP_422_UNPROCESSABLE_ENTITY)


class PollView(IntegracaoHubView):
    """Base das consultas da volta (spec §4, fallback nomeado do app isolado).

    A API genérica não expõe rascunho ao usuário de integração (get_queryset
    do _ProposicaoViewSet filtra por autor); estas consultas vivem atrás da
    permissão própria e devolvem ordenação estável para o cursor do hub.
    """

    def _limite(self, request):
        try:
            limite = int(request.query_params.get('limite', LIMITE_PADRAO))
        except ValueError:
            return LIMITE_PADRAO
        return max(1, min(limite, LIMITE_MAXIMO))

    def _id_gt(self, request):
        try:
            return int(request.query_params.get('id_gt', 0))
        except ValueError:
            return None

    def _desde(self, request):
        valor = request.query_params.get('desde', '')
        desde = parse_datetime(valor)
        if desde and timezone.is_naive(desde):
            desde = timezone.make_aware(desde)
        return desde

    def _resposta(self, itens, serializar):
        return Response({'resultados': [serializar(i) for i in itens]})


class ProposicoesCadastradasPollView(PollView):
    """Inserts de proposição por cursor de id — inclui rascunhos (spec §4)."""

    def get(self, request, *args, **kwargs):
        id_gt = self._id_gt(request)
        if id_gt is None:
            return Response({'detalhe': 'id_gt deve ser inteiro'},
                            status=status.HTTP_400_BAD_REQUEST)
        itens = (Proposicao.objects
                 .filter(id__gt=id_gt, cancelado=False)
                 .select_related('tipo', 'autor', 'content_type')
                 .order_by('id')[:self._limite(request)])
        return self._resposta(itens, serializar_proposicao)


class PollPorDataView(PollView):
    """Paginação por chave composta (data, id).

    Com o cursor só de data e `>=`, uma página inteira de registros com o MESMO
    timestamp devolvia sempre o mesmo valor de cursor: ele não avançava e a fonte
    relia a mesma página para sempre, sem erro e sem nunca progredir. Chave composta
    elimina o empate como classe de problema — `id_gt` desempata dentro do mesmo
    instante (refinamento da reconciliação §1.1).
    """

    campo_cursor = None

    def get(self, request, *args, **kwargs):
        desde = self._desde(request)
        if desde is None:
            return Response(
                {'detalhe': 'desde deve ser um datetime ISO-8601'},
                status=status.HTTP_400_BAD_REQUEST)
        id_gt = self._id_gt(request)
        if id_gt is None:
            return Response({'detalhe': 'id_gt deve ser inteiro'},
                            status=status.HTTP_400_BAD_REQUEST)

        # (campo > desde) OU (campo = desde E id > id_gt) — keyset, sem pular nem repetir.
        depois_do_instante = Q(**{'%s__gt' % self.campo_cursor: desde})
        no_mesmo_instante = (Q(**{self.campo_cursor: desde}) & Q(id__gt=id_gt))

        itens = (Proposicao.objects
                 .filter(depois_do_instante | no_mesmo_instante, cancelado=False)
                 .select_related('tipo', 'autor', 'content_type')
                 .order_by(self.campo_cursor, 'id')[:self._limite(request)])
        return self._resposta(itens, serializar_proposicao)


class ProposicoesEnviadasPollView(PollPorDataView):
    campo_cursor = 'data_envio'


class ProposicoesRecebidasPollView(PollPorDataView):
    campo_cursor = 'data_recebimento'


class ProposicoesDevolvidasPollView(PollPorDataView):
    campo_cursor = 'data_devolucao'


class TramitacoesPollView(PollView):
    """Tramitação é insert-only na v1 (spec §4.1.3) — cursor de id basta."""

    def get(self, request, *args, **kwargs):
        id_gt = self._id_gt(request)
        if id_gt is None:
            return Response({'detalhe': 'id_gt deve ser inteiro'},
                            status=status.HTTP_400_BAD_REQUEST)
        itens = (Tramitacao.objects
                 .filter(id__gt=id_gt)
                 .select_related('status')
                 .order_by('id')[:self._limite(request)])
        return self._resposta(itens, serializar_tramitacao)


class InventarioView(PollView):
    """Lista de conferência para a reconciliação do hub (refinamento §3).

    Devolve **ids**, não objetos: é para o hub comparar com o que ele conhece e
    descobrir o que ficou de fora, não uma segunda via dos dados. O corte é por id
    porque `Proposicao` não tem campo de criação — o que existe são as datas de
    estado (envio, recebimento, devolução), e nenhuma delas serve para "quando
    apareceu". Mesmo filtro dos polls (`cancelado=False`), senão a reconciliação
    apontaria para sempre as canceladas como ausentes.

    O SAPL continua sem conhecer o canônico (spec §1, princípio 2): ele só diz o
    que tem.
    """

    def get(self, request, *args, **kwargs):
        id_gt = self._id_gt(request)
        if id_gt is None:
            return Response({'detalhe': 'id_gt deve ser inteiro'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            tramitacao_id_gt = int(
                request.query_params.get('tramitacao_id_gt', id_gt))
        except ValueError:
            return Response({'detalhe': 'tramitacao_id_gt deve ser inteiro'},
                            status=status.HTTP_400_BAD_REQUEST)

        limite = self._limite(request)
        proposicoes = list(
            Proposicao.objects.filter(id__gt=id_gt, cancelado=False)
            .order_by('id').values_list('id', flat=True)[:limite])
        # Tramitacao vem com a materia junto porque a conferencia do hub NAO e por
        # id de tramitacao: o hub so integra tramitacao de materia que ele conhece
        # (proposicao que virou materia depois do marco). Devolver so o id fazia o
        # hub contar como lacuna toda tramitacao do acervo — falso positivo eterno,
        # visto em 14/08: 500 "ausentes" que na verdade eram historico.
        tramitacoes = [
            {'id': t['id'], 'materia': t['materia_id']}
            for t in Tramitacao.objects.filter(id__gt=tramitacao_id_gt)
            .order_by('id').values('id', 'materia_id')[:limite]]

        return Response({
            'proposicoes': proposicoes,
            'tramitacoes': tramitacoes,
            # Diz se a pagina encheu: o hub sabe que precisa pedir a proxima faixa
            # em vez de concluir que o resto simplesmente nao existe.
            'truncado': len(proposicoes) >= limite or len(tramitacoes) >= limite,
        })


class AssinaturasPendentesPollView(PollView):
    """Fonte de poll da pendência de assinatura — cursor composto `(gerado_em, id)`.

    SÓ devolve matéria com o PDF-alvo já materializado (§5.1): DOCX ainda não
    convertido não sai do SAPL — segue visível apenas na tela local. Item com
    `autores_pendentes` vazio é ruído inofensivo, nunca loop: o cursor avança
    igual.

    **Por que a data entrou no cursor (22/08/2026).** Esta fonte era keyset puro
    por `materia_id`, e a materialização é justamente o passo que pode acontecer
    MUITO depois do protocolo. Alvo criado hoje para uma matéria antiga nasce com
    id abaixo do cursor e nunca mais é lido — sem erro, sem WARN, e a
    reconciliação não cobre assinatura. No acervo de Franco isso valia o acervo
    inteiro: 861 matérias DOCX paradas por conversão quebrada, TODAS com id <
    1076, contra um cursor em 1078. No dia em que a conversão voltasse a
    funcionar, as 861 materializariam de uma vez e sumiriam todas.

    Ordenar por `gerado_em` mata isso na raiz: quem materializa tarde entra pela
    data, não pelo id. E como `gerado_em` é `auto_now`, a retificação
    reapresenta a matéria sozinha — o app precisa saber que o alvo mudou (§5.1),
    e o dedupe do hub (marcador = hash do documento) mata a releitura do mesmo
    estado.

    `desde` ausente mantém o keyset antigo por id, para o hub de versão anterior
    continuar funcionando durante a subida. Some quando as duas pontas estiverem
    na nova versão.
    """

    def get(self, request, *args, **kwargs):
        id_gt = self._id_gt(request)
        if id_gt is None:
            return Response({'detalhe': 'id_gt deve ser inteiro'},
                            status=status.HTTP_400_BAD_REQUEST)

        alvos = (DocumentoParaAssinatura.objects
                 .select_related('materia')
                 .prefetch_related(
                     'materia__autoria_set__autor__operadorautor_set__user'))

        if 'desde' in request.query_params:
            desde = self._desde(request)
            if desde is None:
                return Response(
                    {'detalhe': 'desde deve ser um datetime ISO-8601'},
                    status=status.HTTP_400_BAD_REQUEST)
            depois_do_instante = Q(gerado_em__gt=desde)
            no_mesmo_instante = Q(gerado_em=desde) & Q(materia_id__gt=id_gt)
            alvos = (alvos.filter(depois_do_instante | no_mesmo_instante)
                     .order_by('gerado_em', 'materia_id'))
        else:
            alvos = alvos.filter(materia_id__gt=id_gt).order_by('materia_id')

        alvos = alvos[:self._limite(request)]
        return Response({'resultados': [
            serializar_pendencia(alvo, request) for alvo in alvos]})


class AssinaturasConcluidasPollView(PollView):
    """Matérias com `pdf_assinado` — cursor composto (assinado_em, id).

    Mesmo keyset das fontes por data (proposicoes-enviadas): `(campo > desde)
    OU (campo = desde E id > id_gt)` — empate de timestamp não trava o cursor
    (refinamento da reconciliação §1.1). Multiassinatura reapresenta a matéria
    porque `assinado_em` avança a cada ato — o dedupe do hub mata a releitura
    do mesmo estado (marcador = hash do documento).
    """

    def get(self, request, *args, **kwargs):
        desde = self._desde(request)
        if desde is None:
            return Response(
                {'detalhe': 'desde deve ser um datetime ISO-8601'},
                status=status.HTTP_400_BAD_REQUEST)
        id_gt = self._id_gt(request)
        if id_gt is None:
            return Response({'detalhe': 'id_gt deve ser inteiro'},
                            status=status.HTTP_400_BAD_REQUEST)

        depois_do_instante = Q(assinado_em__gt=desde)
        no_mesmo_instante = Q(assinado_em=desde) & Q(id__gt=id_gt)
        itens = (MateriaLegislativa.objects
                 .filter(depois_do_instante | no_mesmo_instante)
                 .exclude(pdf_assinado__isnull=True)
                 .exclude(pdf_assinado='')
                 .order_by('assinado_em', 'id')[:self._limite(request)])
        return Response({'resultados': [
            serializar_materia_assinada(m, request) for m in itens]})


class DocumentoAssinaturaView(IntegracaoHubView):
    """Serve os bytes do PDF ao hub (token + pode_integrar) — refinamento §5.

    O hub baixa daqui e confere o sha256 do poll antes de repassar: o
    Authorization nunca vaza para o consumidor final (padrão dos anexos).
    """

    campo = None  # 'alvo' | 'assinado'

    def get(self, request, materia_id, *args, **kwargs):
        if self.campo == 'alvo':
            alvo = DocumentoParaAssinatura.objects.filter(
                materia_id=materia_id).first()
            arquivo = alvo.arquivo if alvo else None
        else:
            materia = MateriaLegislativa.objects.filter(
                pk=materia_id).first()
            arquivo = materia.pdf_assinado if (
                materia and materia.pdf_assinado) else None
        if not arquivo:
            raise Http404
        return FileResponse(
            arquivo.open('rb'), content_type='application/pdf')


class DocumentoAlvoView(DocumentoAssinaturaView):
    campo = 'alvo'


class DocumentoAssinadoView(DocumentoAssinaturaView):
    campo = 'assinado'


class RecepcaoAssinaturaView(IntegracaoHubView):
    """Recebe do hub o PDF assinado pelo app (refinamento §5, F2).

    Idempotente por chave (padrão do EventoRecebido); o hash do alvo é
    conferido ANTES de gravar — retificação no meio do caminho (alvo
    regenerado entre o poll e a entrega) devolve 409 e a assinatura sobre
    binário defasado é impossível por construção. A gravação usa o MESMO
    formato da sprint (`assinatura_info`, nome-padrão do arquivo): para a
    tela do SAPL, indistinguível de assinatura local.
    """

    logger = logging.getLogger(__name__)
    parser_classes = (MultiPartParser, FormParser)

    def post(self, request, *args, **kwargs):
        try:
            chave = uuid.UUID(str(request.data.get('chave_idempotencia', '')))
        except ValueError:
            return self._erro('chave_idempotencia ausente ou não é um UUID')

        recebida = AssinaturaRecebida.objects.filter(
            chave_idempotencia=chave).first()
        if recebida:
            self.logger.info(
                'integracao_hub: assinatura %s reentregue — devolvendo '
                'resposta original (matéria %s)', chave, recebida.materia_id)
            return Response(
                {'materia_id': recebida.materia_id,
                 'hash_assinado': recebida.hash_assinado},
                status=status.HTTP_200_OK)

        materia = MateriaLegislativa.objects.filter(
            pk=request.data.get('materia')).first()
        if materia is None:
            return self._erro(
                'materia %s inexistente no SAPL' % request.data.get('materia'))

        autor = Autor.objects.filter(pk=request.data.get('autor')).first()
        if autor is None:
            return self._erro(
                'autor %s inexistente no SAPL — conferir o mapa de identidade '
                'no hub' % request.data.get('autor'))
        if not materia.autoria_set.filter(autor=autor).exists():
            return self._erro(
                'autor %s não está na autoria da matéria %s — a pendência '
                'nunca existiu para ele' % (autor.pk, materia.pk))

        # Autoria jurídica = SEMPRE o vereador titular (ato pessoal e
        # indelegável). O assessor pode OPERAR o ato, mas nunca aparece como
        # signatário. Titular indeterminável falha visível — melhor que gravar
        # a assinatura no nome errado.
        titular = resolver_titular(autor)
        if titular is None:
            return self._erro(
                'autor %s com titular indeterminável (múltiplos operadores e '
                'nenhum/ambíguo Votante do parlamentar) — cadastrar o Votante '
                'titular no SAPL' % autor.pk)

        arquivo = request.FILES.get('pdf_assinado')
        if arquivo is None:
            return self._erro('arquivo pdf_assinado ausente')

        alvo = DocumentoParaAssinatura.objects.filter(materia=materia).first()
        hash_esperado = (request.data.get('hash_alvo_esperado') or '').lower()
        if alvo is None or alvo.hash_sha256 != hash_esperado:
            # Retificação no meio do caminho: o alvo de hoje não é o binário
            # que o app exibiu/assinou (§5.1). O hub relê a pendência nova.
            return Response(
                {'detalhe': 'hash do PDF-alvo divergente — alvo retificado '
                            'após a solicitação',
                 'hash_atual': alvo.hash_sha256 if alvo else None},
                status=status.HTTP_409_CONFLICT)

        conteudo = arquivo.read()
        hash_assinado = hashlib.sha256(conteudo).hexdigest()
        agora = timezone.now()

        # ── Guarda de encadeamento (ADR-0013) ────────────────────────────────
        #
        # O receiver SOBRESCREVE `pdf_assinado`. Se o app assinou o alvo em
        # branco enquanto a matéria já tinha assinatura aqui, o PDF que chega
        # traz UMA assinatura e apaga as anteriores — o `assinatura_info` fica
        # dizendo duas, o documento tendo uma. Dado e artefato divergentes, sem
        # nenhum erro na tela.
        #
        # Isso acontece na janela em que o `DocumentoAssinado` da assinatura
        # feita no SAPL ainda não chegou ao app: sem ele, o encadeamento do
        # amu-backend não acha a irmã ASSINADA e recai no alvo. A janela é real
        # — hub parado, poll atrasado, cursor ainda atrás.
        #
        # A conta que decide não é a do banco, é a do binário: um PDF que
        # substitui N assinaturas precisa trazer pelo menos N+1. Menos que isso
        # é fork, não encadeamento. 409 e nada é gravado — a pendência continua
        # de pé e o app reassina em cima do documento certo, que é o desfecho
        # correto. Perder assinatura em silêncio não é.
        from sapl.materia.views_assinatura import contar_assinaturas_no_pdf

        ja_registradas = len(self._normalizar(materia.assinatura_info))
        if ja_registradas:
            no_binario = contar_assinaturas_no_pdf(conteudo)
            if no_binario is not None and no_binario <= ja_registradas:
                self.logger.error(
                    'materia %s: PDF assinado recebido do app tem %s assinatura(s) '
                    'e a materia ja registra %s — nao encadeou, gravar apagaria '
                    'assinatura. Recusado com 409.',
                    materia.pk, no_binario, ja_registradas)
                return Response(
                    {'detalhe': 'PDF assinado nao encadeia as assinaturas ja '
                                'existentes — assine sobre o documento assinado '
                                'corrente, nao sobre o alvo',
                     'assinaturas_registradas': ja_registradas,
                     'assinaturas_no_pdf': no_binario,
                     'codigo_autenticacao': materia.codigo_autenticacao,
                     'documento_corrente': _url_absoluta(
                         request, 'integracao_hub_documento_assinado',
                         materia.pk) if materia.pdf_assinado else None},
                    status=status.HTTP_409_CONFLICT)

        # Rastro operacional: quem DISPAROU o ato (o vereador ou um assessor
        # agindo por ele). Registro interno, NÃO altera a autoria. O evento do
        # app ainda não carrega a identidade do assessor logado; até lá recai
        # sobre o próprio titular (ver nota no PR).
        operado_por = (request.data.get('operado_por')
                       or titular.username)

        try:
            with transaction.atomic():
                nome = 'materia_%s_assinado_%s.pdf' % (
                    materia.pk, int(agora.timestamp()))
                materia.pdf_assinado.save(
                    nome, ContentFile(conteudo), save=False)

                # APPEND no formato da sprint — multiassinatura incremental.
                #
                # As chaves aqui têm que ser as MESMAS que a página pública de
                # verificação lê (materia_verificar_documento →
                # nome_assinante/cargo/data_assinatura/tipo_certificado_display)
                # e que a rotina NATIVA do SAPL grava (views_assinatura, dict
                # `nova_assinatura`). Antes gravávamos `nome`/`data` e omitíamos
                # `cargo`: a via do app entrava sem nome/cargo/data na tela de
                # verificação, enquanto a via nativa aparecia. Isto expande a
                # rotina nativa para o receiver do hub (app → amu → micro → hub).
                tipo_desc = ''
                if getattr(autor, 'tipo', None) is not None:
                    tipo_desc = (autor.tipo.descricao or '')
                cargo = ('Vereador(a)' if 'parlamentar' in tipo_desc.lower()
                         else (tipo_desc or 'Vereador(a)'))
                tipo_cert = (request.data.get('tipo_certificado') or 'A1').upper()
                tipo_cert_display = (
                    request.data.get('tipo_certificado_display')
                    or 'ICP-Brasil – %s' % tipo_cert)

                assinaturas = self._normalizar(materia.assinatura_info)
                assinaturas.append({
                    # exibidos na verificação pública (mesmas chaves do fluxo nativo)
                    'nome_assinante': request.data.get('nome') or autor.nome,
                    'cargo': cargo,
                    'data_assinatura':
                        timezone.localtime(agora).strftime('%d/%m/%Y %H:%M:%S'),
                    'tipo_certificado': tipo_cert,
                    'tipo_certificado_display': tipo_cert_display,
                    # rastro operacional interno (não exibido na verificação)
                    'signed_by': titular.username,
                    'operado_por': operado_por,
                })
                materia.assinatura_info = assinaturas
                materia.assinado_em = agora
                materia.assinado_por = titular
                if not materia.codigo_autenticacao:
                    # Primeira assinatura gera o código público de verificação,
                    # como no fluxo local — a partir dos bytes do ALVO (é o
                    # documento que a página de autenticação identifica).
                    from sapl.materia.views_assinatura import \
                        _gerar_codigo_autenticacao
                    alvo.arquivo.open('rb')
                    try:
                        materia.codigo_autenticacao = \
                            _gerar_codigo_autenticacao(alvo.arquivo.read())
                    finally:
                        alvo.arquivo.close()
                materia.save()

                AssinaturaRecebida.objects.create(
                    chave_idempotencia=chave, materia=materia,
                    hash_assinado=hash_assinado, operado_por=operado_por)
        except IntegrityError:
            # Entrega concorrente da mesma chave: devolve o que já foi gravado.
            recebida = AssinaturaRecebida.objects.filter(
                chave_idempotencia=chave).first()
            if recebida is None:
                raise
            return Response(
                {'materia_id': recebida.materia_id,
                 'hash_assinado': recebida.hash_assinado},
                status=status.HTTP_200_OK)

        from sapl.materia.pendencias import invalidar_cache_pendencias
        invalidar_cache_pendencias(materia=materia, user=titular)

        self.logger.info(
            'integracao_hub: assinatura %s gravada na matéria %s '
            '(signed_by=%s, autor=%s, operado_por=%s)', chave, materia.pk,
            titular.username, autor.pk, operado_por)
        return Response(
            {'materia_id': materia.pk, 'hash_assinado': hash_assinado},
            status=status.HTTP_201_CREATED)

    def _normalizar(self, info):
        if info is None:
            return []
        if isinstance(info, dict):
            return [info]
        return list(info)

    def _erro(self, detalhe):
        return Response({'detalhe': detalhe},
                        status=status.HTTP_422_UNPROCESSABLE_ENTITY)


class TemplatesProposicaoView(IntegracaoHubView):
    """Template de cada tipo de proposição, para outra plataforma montar o
    mesmo documento (AB#1613).

    Fotografia, não cursor: devolve todos os tipos de uma vez (ou só `?tipo=`),
    o que cobre a carga inicial de uma Câmara e a recarga quando for preciso.
    O aviso de mudança é o poll `templates-proposicao`; a versão de cada tipo é
    o id da última mudança que o afetou. O SAPL só diz o que tem e não conhece
    o tipo do outro lado (spec §1, princípio 2).
    """

    def get(self, request, *args, **kwargs):
        from sapl.materia.models import TipoProposicao
        from .serializacao import serializar_template_do_tipo

        tipos = TipoProposicao.objects.order_by('id')
        if 'tipo' in request.query_params:
            try:
                tipos = tipos.filter(pk=int(request.query_params['tipo']))
            except ValueError:
                return Response({'detalhe': 'tipo deve ser inteiro'},
                                status=status.HTTP_400_BAD_REQUEST)
        return Response({'resultados': [
            serializar_template_do_tipo(t, request) for t in tipos]})


class TemplateArquivoView(IntegracaoHubView):
    """Bytes do `.docx` do template. Só template de proposição: os de matéria,
    norma e documento administrativo ficam fora da integração."""

    def get(self, request, template_id, *args, **kwargs):
        from sapl.base.models import DocumentTemplate
        template = DocumentTemplate.objects.filter(
            pk=template_id, tipo_conteudo='proposicao').first()
        if template is None or not template.arquivo:
            raise Http404
        return FileResponse(
            template.arquivo.open('rb'),
            content_type='application/vnd.openxmlformats-officedocument.'
                         'wordprocessingml.document')


class TemplatesProposicaoPollView(PollView):
    """Aviso de mudança de template — cursor de id, insert-only como a
    tramitação. Cada item diz qual tipo reler (None = todos os sem template
    próprio); o conteúdo vem da rota de templates."""

    def get(self, request, *args, **kwargs):
        from .models import MudancaTemplate
        from .serializacao import serializar_mudanca_template

        id_gt = self._id_gt(request)
        if id_gt is None:
            return Response({'detalhe': 'id_gt deve ser inteiro'},
                            status=status.HTTP_400_BAD_REQUEST)
        itens = (MudancaTemplate.objects.filter(id__gt=id_gt)
                 .order_by('id')[:self._limite(request)])
        return self._resposta(itens, serializar_mudanca_template)
