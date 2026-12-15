"""Rota que recebe no rascunho o documento montado pelo app (AB#1619).

Regra na spec do SAPL §10.1 (knowledge/products/sapl/product-specs/feature-specs/
SAPL_Integracao_Hub_Spec.md).
"""
import hashlib
import uuid

import pytest
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from model_bakery import baker
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from sapl.base.models import AppConfig, Autor
from sapl.integracao_hub.models import AnexoProposicao, DocumentoRecebido
from sapl.materia.models import (AutoriaProposicao, MateriaLegislativa,
                                 Proposicao, TipoProposicao)
from sapl.utils import SEPARADOR_HASH_PROPOSICAO

PDF_V1 = b'%PDF-1.4\n1 0 obj << >> endobj\nversao 1 do app\n%%EOF\n'
PDF_V2 = b'%PDF-1.4\n1 0 obj << >> endobj\nversao 2 do app\n%%EOF\n'
PDF_V3 = b'%PDF-1.4\n1 0 obj << >> endobj\nversao 3 do app\n%%EOF\n'
PDF_GABINETE = b'%PDF-1.4\n1 0 obj << >> endobj\ntexto do gabinete\n%%EOF\n'


def url(proposicao_id):
    return '/api/integracao/proposicoes/%s/documento/' % proposicao_id


def sha256(conteudo):
    return hashlib.sha256(conteudo).hexdigest()


@pytest.fixture(autouse=True)
def midia_temporaria(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


@pytest.fixture()
def app_config(db):
    # AppConfig.attr guarda em cache; sem limpar, um teste herda o recibo do outro.
    cache.clear()
    config = AppConfig.objects.create(receber_recibo_proposicao=False)
    yield config
    cache.clear()


@pytest.fixture()
def usuario_hub(db):
    usuario = baker.make('auth.User', username='hub-teste')
    usuario.user_permissions.add(Permission.objects.get(
        content_type__app_label='integracao_hub', codename='pode_integrar'))
    return usuario


@pytest.fixture()
def cliente_hub(usuario_hub):
    # get_or_create: sapl/api/signals.py ja cria o token no post_save do usuario.
    token, _ = Token.objects.get_or_create(user=usuario_hub)
    cliente = APIClient()
    cliente.credentials(HTTP_AUTHORIZATION='Token %s' % token.key)
    return cliente


@pytest.fixture()
def autor(db):
    return baker.make(Autor)


@pytest.fixture()
def rascunho(db, autor):
    tipo = baker.make(
        TipoProposicao,
        content_type=ContentType.objects.get_for_model(MateriaLegislativa))
    return baker.make(Proposicao, autor=autor, tipo=tipo,
                      ano=timezone.now().year, data_envio=None,
                      texto_original=None)


def entregar(cliente, proposicao, conteudo, versao=1, autor=None,
             chave=None, nome='proposicao.pdf', hash_sha256=None):
    dados = {
        'chave_idempotencia': str(chave or uuid.uuid4()),
        'versao': versao,
        'hash_sha256': hash_sha256 or sha256(conteudo),
        'autor': (autor or proposicao.autor).pk,
        'arquivo': SimpleUploadedFile(nome, conteudo, 'application/pdf'),
    }
    return cliente.post(url(proposicao.pk), dados, format='multipart')


def bytes_do_texto(proposicao):
    proposicao.refresh_from_db()
    with proposicao.texto_original.open('rb') as arquivo:
        return arquivo.read()


# ── gravar ────────────────────────────────────────────────────────────────────

@pytest.mark.django_db(transaction=False)
def test_grava_documento_como_texto_original(cliente_hub, app_config,
                                             rascunho, usuario_hub):
    resposta = entregar(cliente_hub, rascunho, PDF_V1)

    assert resposta.status_code == 201
    assert resposta.data == {
        'proposicao_id': rascunho.pk, 'versao': 1,
        'hash_sha256': sha256(PDF_V1), 'texto_anterior_guardado': False}
    assert bytes_do_texto(rascunho) == PDF_V1
    assert rascunho.data_envio is None  # continua rascunho: o envio e da AB#1620
    assert rascunho.user == usuario_hub
    assert DocumentoRecebido.objects.get().hash_sha256 == sha256(PDF_V1)


@pytest.mark.django_db(transaction=False)
def test_codigo_do_recibo_e_recalculado_como_na_tela(
        cliente_hub, app_config, rascunho):
    entregar(cliente_hub, rascunho, PDF_V1)

    rascunho.refresh_from_db()
    # Mesmo formato do gerar_hash_arquivo do form: o "Receber Proposicao" do
    # protocolo localiza a proposicao pela pk no fim do codigo.
    assert rascunho.hash_code == 'P%s%s%s' % (
        hashlib.md5(PDF_V1).hexdigest(), SEPARADOR_HASH_PROPOSICAO,
        rascunho.pk)


@pytest.mark.django_db(transaction=False)
def test_com_recibo_ligado_o_codigo_fica_vazio(cliente_hub, app_config,
                                               rascunho):
    app_config.receber_recibo_proposicao = True
    app_config.save()
    cache.clear()

    entregar(cliente_hub, rascunho, PDF_V1)

    rascunho.refresh_from_db()
    assert rascunho.hash_code == ''


@pytest.mark.django_db(transaction=False)
def test_versao_maior_substitui(cliente_hub, app_config, rascunho):
    entregar(cliente_hub, rascunho, PDF_V1, versao=1)

    resposta = entregar(cliente_hub, rascunho, PDF_V2, versao=2)

    assert resposta.status_code == 201
    assert bytes_do_texto(rascunho) == PDF_V2
    # A v1 era do proprio app, que ja a tem: nao vira anexo.
    assert resposta.data['texto_anterior_guardado'] is False
    assert not AnexoProposicao.objects.exists()


@pytest.mark.django_db(transaction=False)
def test_mesmo_nome_de_arquivo_nao_sobrescreve_o_texto_gravado(
        cliente_hub, app_config, rascunho):
    entregar(cliente_hub, rascunho, PDF_V1, versao=1, nome='proposicao.pdf')
    rascunho.refresh_from_db()
    nome_v1 = rascunho.texto_original.name

    resposta = entregar(cliente_hub, rascunho, PDF_V2, versao=2,
                        nome='proposicao.pdf')

    assert resposta.status_code == 201
    rascunho.refresh_from_db()
    assert rascunho.texto_original.name != nome_v1
    assert rascunho.texto_original.name.endswith('proposicao-v2.pdf')
    assert bytes_do_texto(rascunho) == PDF_V2


@pytest.mark.django_db(transaction=False)
def test_falha_depois_de_gravar_nao_perde_o_texto_anterior(
        cliente_hub, app_config, rascunho, monkeypatch):
    # OverwriteStorage apaga o arquivo de mesmo nome fora da transação: se o
    # nome novo fosse igual, o rollback deixaria o registro apontando para os
    # bytes da versão nova e o texto anterior sumiria. O atomic da view vira
    # savepoint dentro do teste, e a falha desfaz o banco até ele.
    entregar(cliente_hub, rascunho, PDF_V1, versao=1, nome='proposicao.pdf')

    def quebra(*args, **kwargs):
        raise RuntimeError('falha simulada depois da gravação do arquivo')

    monkeypatch.setattr(DocumentoRecebido.objects, 'create', quebra)
    with pytest.raises(RuntimeError):
        entregar(cliente_hub, rascunho, PDF_V2, versao=2,
                 nome='proposicao.pdf')

    assert bytes_do_texto(rascunho) == PDF_V1
    assert DocumentoRecebido.objects.get().versao == 1


@pytest.mark.django_db(transaction=False)
def test_proposicao_devolvida_recebe_a_versao_corrigida(
        cliente_hub, app_config, rascunho):
    rascunho.data_devolucao = timezone.now()  # devolver zera data_envio
    rascunho.justificativa_devolucao = 'Falta a justificativa'
    rascunho.save()

    resposta = entregar(cliente_hub, rascunho, PDF_V2, versao=2)

    assert resposta.status_code == 201
    assert bytes_do_texto(rascunho) == PDF_V2


@pytest.mark.django_db(transaction=False)
def test_fotos_e_coautores_continuam(cliente_hub, app_config, rascunho):
    foto = AnexoProposicao.objects.create(
        proposicao=rascunho, arquivo=ContentFile(b'jpg', name='rua.jpg'),
        nome_original='rua.jpg', mime='image/jpeg', tamanho_bytes=3,
        hash_sha256=sha256(b'jpg'))
    coautor = AutoriaProposicao.objects.create(
        proposicao=rascunho, autor=baker.make(Autor))
    ementa = rascunho.descricao

    entregar(cliente_hub, rascunho, PDF_V1)

    rascunho.refresh_from_db()
    assert list(rascunho.anexos_do_app.all()) == [foto]
    assert list(rascunho.coautores.all()) == [coautor]
    assert rascunho.descricao == ementa


# ── nada se perde: texto alterado pela tela ──────────────────────────────────

@pytest.mark.django_db(transaction=False)
def test_texto_que_ja_estava_no_rascunho_vira_anexo(cliente_hub, app_config,
                                                    rascunho):
    rascunho.texto_original.save('gabinete.pdf', ContentFile(PDF_GABINETE))

    resposta = entregar(cliente_hub, rascunho, PDF_V1)

    assert resposta.status_code == 201
    assert resposta.data['texto_anterior_guardado'] is True
    anexo = DocumentoRecebido.objects.get().texto_anterior
    assert anexo.nome_original.startswith('texto-anterior-')
    assert anexo.nome_original.endswith('.pdf')
    assert anexo.hash_sha256 == sha256(PDF_GABINETE)
    with anexo.arquivo.open('rb') as arquivo:
        assert arquivo.read() == PDF_GABINETE
    assert bytes_do_texto(rascunho) == PDF_V1


@pytest.mark.django_db(transaction=False)
def test_troca_pela_tela_depois_do_app_vira_anexo(cliente_hub, app_config,
                                                  rascunho):
    entregar(cliente_hub, rascunho, PDF_V1, versao=1)
    rascunho.refresh_from_db()
    rascunho.texto_original.save('gabinete.pdf', ContentFile(PDF_GABINETE))

    resposta = entregar(cliente_hub, rascunho, PDF_V2, versao=2)

    assert resposta.data['texto_anterior_guardado'] is True
    anexo = DocumentoRecebido.objects.get(versao=2).texto_anterior
    assert anexo.hash_sha256 == sha256(PDF_GABINETE)
    assert bytes_do_texto(rascunho) == PDF_V2


@pytest.mark.django_db(transaction=False)
def test_registro_sem_arquivo_no_disco_nao_trava(cliente_hub, app_config,
                                                 rascunho):
    Proposicao.objects.filter(pk=rascunho.pk).update(
        texto_original='proposicao/sumiu.pdf')
    rascunho.refresh_from_db()

    resposta = entregar(cliente_hub, rascunho, PDF_V1)

    assert resposta.status_code == 201
    assert resposta.data['texto_anterior_guardado'] is False
    assert bytes_do_texto(rascunho) == PDF_V1


# ── reentrega e versao atrasada ──────────────────────────────────────────────

@pytest.mark.django_db(transaction=False)
def test_reentrega_devolve_a_mesma_resposta(cliente_hub, app_config, rascunho):
    chave = uuid.uuid4()

    primeira = entregar(cliente_hub, rascunho, PDF_V1, chave=chave)
    segunda = entregar(cliente_hub, rascunho, PDF_V1, chave=chave)

    assert primeira.status_code == 201
    assert segunda.status_code == 200
    assert segunda.data == primeira.data
    assert DocumentoRecebido.objects.count() == 1


@pytest.mark.django_db(transaction=False)
def test_versao_atrasada_nao_volta_o_texto_nem_vira_recusa(
        cliente_hub, app_config, rascunho):
    entregar(cliente_hub, rascunho, PDF_V3, versao=3)

    resposta = entregar(cliente_hub, rascunho, PDF_V2, versao=2)

    assert resposta.status_code == 200
    assert resposta.data['versao'] == 3
    assert resposta.data['hash_sha256'] == sha256(PDF_V3)
    assert bytes_do_texto(rascunho) == PDF_V3


@pytest.mark.django_db(transaction=False)
def test_versao_atrasada_em_proposicao_enviada_tambem_e_200(
        cliente_hub, app_config, rascunho):
    entregar(cliente_hub, rascunho, PDF_V3, versao=3)
    Proposicao.objects.filter(pk=rascunho.pk).update(data_envio=timezone.now())

    resposta = entregar(cliente_hub, rascunho, PDF_V2, versao=2)

    assert resposta.status_code == 200  # a ordem da spec: versao antes do estado


# ── recusas: o legislativo decide ────────────────────────────────────────────

@pytest.mark.django_db(transaction=False)
def test_proposicao_enviada_recusa_e_nao_troca(cliente_hub, app_config,
                                               rascunho):
    entregar(cliente_hub, rascunho, PDF_V1, versao=1)
    Proposicao.objects.filter(pk=rascunho.pk).update(data_envio=timezone.now())

    resposta = entregar(cliente_hub, rascunho, PDF_V2, versao=2)

    assert resposta.status_code == 409
    assert resposta.data == {'codigo': 'ja_enviada',
                             'mensagem': 'Proposição já foi enviada.',
                             'hash_atual': sha256(PDF_V1)}
    assert bytes_do_texto(rascunho) == PDF_V1


@pytest.mark.django_db(transaction=False)
def test_proposicao_recebida_recusa_com_o_codigo_dela(
        cliente_hub, app_config, rascunho):
    agora = timezone.now()
    Proposicao.objects.filter(pk=rascunho.pk).update(
        data_envio=agora, data_recebimento=agora)

    resposta = entregar(cliente_hub, rascunho, PDF_V1)

    assert resposta.status_code == 409
    assert resposta.data['codigo'] == 'ja_recebida'
    assert resposta.data['mensagem'] == 'Proposição já foi enviada e recebida.'
    assert resposta.data['hash_atual'] is None  # nao havia texto gravado


# ── defeito de integracao: 422 e 404 (FALHA_MANUAL no hub) ───────────────────

@pytest.mark.django_db(transaction=False)
def test_hash_diferente_nao_grava(cliente_hub, app_config, rascunho):
    resposta = entregar(cliente_hub, rascunho, PDF_V1,
                        hash_sha256=sha256(b'outra coisa'))

    assert resposta.status_code == 422
    rascunho.refresh_from_db()
    assert not rascunho.texto_original
    assert not DocumentoRecebido.objects.exists()


@pytest.mark.django_db(transaction=False)
def test_autor_diferente_nao_grava(cliente_hub, app_config, rascunho):
    resposta = entregar(cliente_hub, rascunho, PDF_V1,
                        autor=baker.make(Autor))

    assert resposta.status_code == 422
    assert 'autor' in resposta.data['detalhe']
    rascunho.refresh_from_db()
    assert not rascunho.texto_original


@pytest.mark.django_db(transaction=False)
def test_arquivo_acima_do_limite_do_sapl(cliente_hub, app_config, rascunho,
                                         monkeypatch):
    monkeypatch.setattr('sapl.utils.MAX_DOC_UPLOAD_SIZE', 10)

    resposta = entregar(cliente_hub, rascunho, PDF_V1)

    assert resposta.status_code == 422
    assert not DocumentoRecebido.objects.exists()


@pytest.mark.django_db(transaction=False)
def test_tipo_de_arquivo_nao_aceito(cliente_hub, app_config, rascunho):
    png = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32

    resposta = entregar(cliente_hub, rascunho, png, nome='proposicao.pdf')

    assert resposta.status_code == 422
    assert 'Tipo de arquivo' in resposta.data['detalhe']


@pytest.mark.django_db(transaction=False)
def test_proposicao_inexistente_da_404(cliente_hub, app_config, autor):
    fantasma = Proposicao(pk=999999, autor=autor)

    resposta = entregar(cliente_hub, fantasma, PDF_V1)

    assert resposta.status_code == 404


@pytest.mark.django_db(transaction=False)
@pytest.mark.parametrize('campo, valor', [
    ('chave_idempotencia', 'nao-e-uuid'),
    ('versao', '0'),
    ('hash_sha256', 'ABC'),
    ('autor', 'x'),
])
def test_pedido_mal_formado_da_422(cliente_hub, app_config, rascunho, campo,
                                   valor):
    dados = {
        'chave_idempotencia': str(uuid.uuid4()), 'versao': 1,
        'hash_sha256': sha256(PDF_V1), 'autor': rascunho.autor.pk,
        'arquivo': SimpleUploadedFile('p.pdf', PDF_V1, 'application/pdf'),
    }
    dados[campo] = valor

    resposta = cliente_hub.post(url(rascunho.pk), dados, format='multipart')

    assert resposta.status_code == 422


@pytest.mark.django_db(transaction=False)
def test_sem_arquivo_da_422(cliente_hub, app_config, rascunho):
    resposta = cliente_hub.post(url(rascunho.pk), {
        'chave_idempotencia': str(uuid.uuid4()), 'versao': 1,
        'hash_sha256': sha256(PDF_V1), 'autor': rascunho.autor.pk,
    }, format='multipart')

    assert resposta.status_code == 422


@pytest.mark.django_db(transaction=False)
def test_sem_permissao_da_403(db, app_config, rascunho):
    usuario = baker.make('auth.User', username='sem-permissao')
    token, _ = Token.objects.get_or_create(user=usuario)
    cliente = APIClient()
    cliente.credentials(HTTP_AUTHORIZATION='Token %s' % token.key)

    assert entregar(cliente, rascunho, PDF_V1).status_code == 403
