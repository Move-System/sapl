"""AB#1613 — o SAPL disponibiliza à integração o template de cada tipo de
proposição: arquivo, versão, variáveis e o aviso de mudança."""
import base64
import hashlib
from io import BytesIO

import pytest
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Pt
from model_bakery import baker
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from sapl import variaveis_template as vt
from sapl.base.models import DocumentTemplate
from sapl.integracao_hub.models import MudancaTemplate
from sapl.materia.models import TipoProposicao

ROTA = '/api/integracao/templates-proposicao/'
POLL = '/api/integracao/poll/templates-proposicao/'


# PNG de 1x1, só para existir uma imagem no parágrafo.
PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGA'
    'WjR9awAAAABJRU5ErkJggg==')


def _docx(*paragrafos, cabecalho=None):
    documento = Document()
    for texto in paragrafos:
        documento.add_paragraph(texto)
    if cabecalho:
        documento.sections[0].header.paragraphs[0].text = cabecalho
    saida = BytesIO()
    documento.save(saida)
    return saida.getvalue()


def _tipo(descricao):
    # content_type do TipoProposicao é o meta-tipo de incorporação, NOT NULL.
    from sapl.materia.models import TipoMateriaLegislativa
    return baker.make(
        TipoProposicao, descricao=descricao,
        content_type=ContentType.objects.get_for_model(TipoMateriaLegislativa))


def _template(tipo=None, conteudo=None, **campos):
    conteudo = conteudo or _docx('{ementa}', '{texto}', '{data_documento}')
    dados = dict(nome='Template', tipo_conteudo='proposicao', ativo=True)
    if tipo is not None:
        dados['content_type'] = ContentType.objects.get_for_model(
            TipoProposicao)
        dados['object_id'] = tipo.pk
    dados.update(campos)
    return DocumentTemplate.objects.create(
        arquivo=SimpleUploadedFile('t.docx', conteudo), **dados)


@pytest.fixture(autouse=True)
def midia_temporaria(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


@pytest.fixture()
def cliente_hub(db):
    usuario = baker.make('auth.User', username='hub-teste')
    usuario.user_permissions.add(Permission.objects.get(
        content_type__app_label='integracao_hub', codename='pode_integrar'))
    token, _ = Token.objects.get_or_create(user=usuario)
    cliente = APIClient()
    cliente.credentials(HTTP_AUTHORIZATION='Token %s' % token.key)
    return cliente


def _do_tipo(resposta, tipo):
    return next(r for r in resposta.data['resultados']
                if r['tipo']['id'] == tipo.pk)


# ── leitura das marcações ────────────────────────────────────────────────────

def test_marcacao_quebrada_em_varios_runs_e_achada():
    documento = Document()
    paragrafo = documento.add_paragraph()
    for pedaco in ('Indico {', 'justifi', 'cativa} e {local}'):
        paragrafo.add_run(pedaco)
    saida = BytesIO()
    documento.save(saida)
    saida.seek(0)

    assert vt.marcacoes_do_docx(saida) == ['justificativa', 'local']


def test_marcacao_em_tabela_e_cabecalho_sem_repetir():
    documento = Document()
    documento.sections[0].header.paragraphs[0].text = '{nome_vereador}'
    documento.add_table(rows=1, cols=1).cell(0, 0).text = '{texto} {texto}'
    saida = BytesIO()
    documento.save(saida)
    saida.seek(0)

    assert sorted(vt.marcacoes_do_docx(saida)) == ['nome_vereador', 'texto']


def test_marcacao_sem_configuracao_vale_como_opcional():
    class Template:
        variaveis = {'justificativa': {'obrigatoria': True, 'ajuda': 'Por quê'}}

    resultado = {v['codigo']: v for v in vt.variaveis(
        Template(), ['ementa', 'justificativa', 'nome_vereador'])}

    assert resultado['justificativa']['obrigatoria'] is True
    assert resultado['justificativa']['ajuda'] == 'Por quê'
    assert resultado['nome_vereador'] == {
        'codigo': 'nome_vereador', 'rotulo': 'Nome vereador', 'ajuda': '',
        'obrigatoria': False, 'origem': 'plataforma'}
    assert resultado['ementa']['origem'] == 'sapl'


# ── rota de templates ────────────────────────────────────────────────────────

@pytest.mark.django_db(transaction=False)
def test_template_de_indicacao_com_marcacoes(cliente_hub):
    indicacao = _tipo('Indicação')
    conteudo = _docx('{ementa}', '{texto}', '{data_documento}')
    template = _template(indicacao, conteudo, variaveis={
        'texto': {'obrigatoria': True, 'ajuda': 'O que você pede'}})

    resposta = cliente_hub.get(ROTA)

    assert resposta.status_code == 200
    item = _do_tipo(resposta, indicacao)
    assert item['template']['id'] == template.pk
    assert item['template']['origem'] == 'especifico'
    assert item['template']['hash_sha256'] == \
        hashlib.sha256(conteudo).hexdigest()
    assert [v['codigo'] for v in item['template']['variaveis']] == \
        ['ementa', 'texto', 'data_documento']
    assert item['versao'] > 0
    texto = next(v for v in item['template']['variaveis']
                 if v['codigo'] == 'texto')
    assert texto['obrigatoria'] is True
    assert texto['ajuda'] == 'O que você pede'
    assert texto['origem'] == 'plataforma'


@pytest.mark.django_db(transaction=False)
def test_tipo_sem_template_proprio_usa_o_generico(cliente_hub):
    requerimento = _tipo('Requerimento')
    generico = _template(None, nome='Genérico')

    item = _do_tipo(cliente_hub.get(ROTA), requerimento)

    assert item['template']['id'] == generico.pk
    assert item['template']['origem'] == 'generico'


@pytest.mark.django_db(transaction=False)
def test_padrao_vence_o_mais_recente(cliente_hub):
    indicacao = _tipo('Indicação')
    padrao = _template(indicacao, nome='Padrão', padrao=True)
    _template(indicacao, nome='Mais novo')

    item = _do_tipo(cliente_hub.get(ROTA), indicacao)

    assert item['template']['id'] == padrao.pk


@pytest.mark.django_db(transaction=False)
def test_tipo_sem_template_nenhum(cliente_hub):
    mocao = _tipo('Moção')

    item = _do_tipo(cliente_hub.get(ROTA), mocao)

    assert item['template'] is None


@pytest.mark.django_db(transaction=False)
def test_filtro_por_tipo(cliente_hub):
    indicacao = _tipo('Indicação')
    _tipo('Moção')

    resposta = cliente_hub.get(ROTA, {'tipo': indicacao.pk})

    assert [r['tipo']['id'] for r in resposta.data['resultados']] == \
        [indicacao.pk]


@pytest.mark.django_db(transaction=False)
def test_obrigatoriedade_e_do_template_de_cada_tipo(cliente_hub):
    indicacao = _tipo('Indicação')
    requerimento = _tipo('Requerimento')
    arquivo = _docx('{ementa}', '{justificativa}')
    _template(indicacao, arquivo, variaveis={
        'justificativa': {'obrigatoria': False}})
    _template(requerimento, arquivo, variaveis={
        'justificativa': {'obrigatoria': True}})

    resposta = cliente_hub.get(ROTA)

    def obrigatoria(tipo):
        return next(v['obrigatoria'] for v in
                    _do_tipo(resposta, tipo)['template']['variaveis']
                    if v['codigo'] == 'justificativa')
    assert obrigatoria(indicacao) is False
    assert obrigatoria(requerimento) is True


@pytest.mark.django_db(transaction=False)
def test_arquivo_ilegivel_nao_derruba_a_rota(cliente_hub):
    indicacao = _tipo('Indicação')
    _template(indicacao, b'isto nao e um docx')

    item = _do_tipo(cliente_hub.get(ROTA), indicacao)

    assert item['template'] is None
    assert 'ilegível' in item['erro']


@pytest.mark.django_db(transaction=False)
def test_arquivo_do_template_bate_com_o_hash(cliente_hub):
    indicacao = _tipo('Indicação')
    _template(indicacao)
    item = _do_tipo(cliente_hub.get(ROTA), indicacao)

    resposta = cliente_hub.get(item['template']['arquivo'])

    assert resposta.status_code == 200
    corpo = b''.join(resposta.streaming_content)
    assert hashlib.sha256(corpo).hexdigest() == \
        item['template']['hash_sha256']


@pytest.mark.django_db(transaction=False)
def test_arquivo_de_template_de_materia_nao_sai(cliente_hub):
    de_materia = _template(None, tipo_conteudo='materia')

    resposta = cliente_hub.get(ROTA + '%s/arquivo/' % de_materia.pk)

    assert resposta.status_code == 404


@pytest.mark.django_db(transaction=False)
def test_rota_sem_permissao_da_403(db):
    usuario = baker.make('auth.User', username='sem-permissao')
    token, _ = Token.objects.get_or_create(user=usuario)
    cliente = APIClient()
    cliente.credentials(HTTP_AUTHORIZATION='Token %s' % token.key)

    assert cliente.get(ROTA).status_code == 403
    assert cliente.get(POLL, {'id_gt': 0}).status_code == 403


# ── aviso de mudança e versão ────────────────────────────────────────────────

@pytest.mark.django_db(transaction=False)
def test_arquivo_trocado_gera_aviso_e_versao_nova(cliente_hub):
    indicacao = _tipo('Indicação')
    template = _template(indicacao)
    antes = _do_tipo(cliente_hub.get(ROTA), indicacao)
    cursor = MudancaTemplate.objects.order_by('-id').first().id

    template.arquivo.save('novo.docx', SimpleUploadedFile(
        'novo.docx', _docx('{ementa}', '{local}')), save=True)

    poll = cliente_hub.get(POLL, {'id_gt': cursor})
    assert [(m['template'], m['tipo_proposicao'], m['acao'])
            for m in poll.data['resultados']] == \
        [(template.pk, indicacao.pk, 'salvo')]
    depois = _do_tipo(cliente_hub.get(ROTA), indicacao)
    assert depois['versao'] > antes['versao']
    assert depois['template']['hash_sha256'] != \
        antes['template']['hash_sha256']


@pytest.mark.django_db(transaction=False)
def test_exclusao_avisa_e_versao_continua_subindo(cliente_hub):
    indicacao = _tipo('Indicação')
    generico = _template(None, nome='Genérico')
    proprio = _template(indicacao, nome='Próprio')
    antes = _do_tipo(cliente_hub.get(ROTA), indicacao)
    proprio_id = proprio.pk

    proprio.delete()

    ultima = MudancaTemplate.objects.order_by('-id').first()
    assert (ultima.template_id, ultima.tipo_proposicao_id, ultima.acao) == \
        (proprio_id, indicacao.pk, MudancaTemplate.EXCLUIDO)
    depois = _do_tipo(cliente_hub.get(ROTA), indicacao)
    assert depois['template']['id'] == generico.pk
    assert depois['versao'] > antes['versao']


@pytest.mark.django_db(transaction=False)
def test_desativar_avisa(cliente_hub):
    indicacao = _tipo('Indicação')
    template = _template(indicacao)
    cursor = MudancaTemplate.objects.order_by('-id').first().id

    template.ativo = False
    template.save()

    poll = cliente_hub.get(POLL, {'id_gt': cursor})
    assert len(poll.data['resultados']) == 1
    assert _do_tipo(cliente_hub.get(ROTA), indicacao)['template'] is None


@pytest.mark.django_db(transaction=False)
def test_trocar_de_tipo_avisa_os_dois_tipos(cliente_hub):
    indicacao = _tipo('Indicação')
    requerimento = _tipo('Requerimento')
    template = _template(indicacao)
    cursor = MudancaTemplate.objects.order_by('-id').first().id

    template.object_id = requerimento.pk
    template.save()

    tipos = [m['tipo_proposicao'] for m in
             cliente_hub.get(POLL, {'id_gt': cursor}).data['resultados']]
    assert tipos == [indicacao.pk, requerimento.pk]


@pytest.mark.django_db(transaction=False)
def test_template_de_materia_nao_gera_aviso(cliente_hub):
    antes = MudancaTemplate.objects.count()

    _template(None, tipo_conteudo='materia')

    assert MudancaTemplate.objects.count() == antes


@pytest.mark.django_db(transaction=False)
def test_falha_no_registro_nao_derruba_o_save(monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError('banco fora')
    monkeypatch.setattr(MudancaTemplate.objects, 'create', explode)

    template = _template(None)

    assert DocumentTemplate.objects.filter(pk=template.pk).exists()


@pytest.mark.django_db(transaction=False)
def test_poll_id_gt_invalido_da_400(cliente_hub):
    assert cliente_hub.get(POLL, {'id_gt': 'x'}).status_code == 400


# ── tela do SAPL ────────────────────────────────────────────────────────────

def _textos(stream):
    stream.seek(0)
    return '\n'.join(p.text for p in Document(stream).paragraphs)


@pytest.mark.django_db(transaction=False)
def test_tela_do_sapl_nao_mostra_marcacao_crua():
    from sapl.utils_template import criar_documento_com_template
    indicacao = _tipo('Indicação')
    _template(indicacao, _docx(
        'Ementa: {ementa}', 'Justificativa: {justificativa}', 'Em {data}'))

    texto = _textos(criar_documento_com_template(
        'proposicao', indicacao, {'titulo': 'Indicação', 'descricao': 'Poda'}))

    assert '{justificativa}' not in texto
    assert 'Justificativa: ' in texto
    assert 'Ementa: Poda' in texto       # o que já funcionava continua
    assert '{data}' not in texto


@pytest.mark.django_db(transaction=False)
def test_template_de_materia_continua_como_antes():
    from sapl.utils_template import criar_documento_com_template
    _template(None, _docx('Ementa: {ementa}', 'Outra: {qualquer}'),
              tipo_conteudo='materia')

    texto = _textos(criar_documento_com_template(
        'materia', None, {'titulo': 'PL', 'descricao': 'Poda'}))

    assert 'Ementa: Poda' in texto
    assert 'Outra: {qualquer}' in texto  # fora do card: nada muda


def _docx_com_runs(*runs, **campos):
    """Template de proposição com um parágrafo só, em pedaços formatados:
    (texto, negrito)."""
    doc = Document()
    p = doc.add_paragraph()
    for texto, negrito in runs:
        run = p.add_run(texto)
        run.bold = negrito
        run.font.name = 'Arial'
        run.font.size = Pt(13)
    buf = BytesIO()
    doc.save(buf)
    tipo = _tipo('Indicação')
    _template(tipo, buf.getvalue(), **campos)
    return tipo


def _criar(tipo, descricao='Tapa-buraco', conteudo='proposicao'):
    from sapl.utils_template import criar_documento_com_template
    return Document(criar_documento_com_template(
        conteudo, tipo, {'titulo': 'T', 'descricao': descricao}))


def _formatos(paragrafo):
    return [(r.text, r.bold, r.font.name, r.font.size)
            for r in paragrafo.runs if r.text]


@pytest.mark.django_db(transaction=False)
def test_troca_mantem_a_formatacao_do_paragrafo():
    tipo = _docx_com_runs(
        ('I N D I C O', True), (' o serviço de {ementa}, {onde}.', None))

    p = _criar(tipo).paragraphs[0]

    assert _formatos(p) == [
        ('I N D I C O', True, 'Arial', Pt(13)),
        (' o serviço de Tapa-buraco, .', None, 'Arial', Pt(13))]


@pytest.mark.django_db(transaction=False)
def test_marcacao_partida_pelo_word_sai_com_o_formato_de_onde_comeca():
    tipo = _docx_com_runs(
        ('Assunto: ', None), ('{eme', True), ('nta', None), ('} (fim)', None))

    p = _criar(tipo).paragraphs[0]

    assert _formatos(p) == [
        ('Assunto: ', None, 'Arial', Pt(13)),
        ('Tapa-buraco', True, 'Arial', Pt(13)),
        (' (fim)', None, 'Arial', Pt(13))]


@pytest.mark.django_db(transaction=False)
def test_varias_marcacoes_no_mesmo_pedaco():
    tipo = _docx_com_runs(('{ementa} / {onde} / {ementa}', True),)

    p = _criar(tipo).paragraphs[0]

    assert _formatos(p) == [
        ('Tapa-buraco /  / Tapa-buraco', True, 'Arial', Pt(13))]


@pytest.mark.django_db(transaction=False)
def test_ementa_com_quebra_de_linha_continua_em_linhas():
    tipo = _docx_com_runs(('Ementa: {ementa}.', True),)

    p = _criar(tipo, 'linha 1\nlinha 2').paragraphs[0]

    assert p.text == 'Ementa: linha 1\nlinha 2.'
    assert [r.bold for r in p.runs] == [True]


@pytest.mark.django_db(transaction=False)
def test_sem_ementa_a_marcacao_sai_em_branco():
    tipo = _docx_com_runs(('Ementa: {ementa}.', None),)

    assert _criar(tipo, None).paragraphs[0].text == 'Ementa: .'


@pytest.mark.django_db(transaction=False)
def test_quebra_de_pagina_gravada_pelo_word_nao_esconde_a_marcacao():
    doc = Document()
    r = doc.add_paragraph().add_run('{eme')
    r._r.append(OxmlElement('w:lastRenderedPageBreak'))
    resto = OxmlElement('w:t')
    resto.text = 'nta}'
    r._r.append(resto)
    buf = BytesIO()
    doc.save(buf)
    tipo = _tipo('Indicação')
    _template(tipo, buf.getvalue())

    assert _criar(tipo).paragraphs[0].text == 'Tapa-buraco'


@pytest.mark.django_db(transaction=False)
def test_troca_nao_apaga_imagem_do_paragrafo():
    doc = Document()
    p = doc.add_paragraph()
    p.add_run().add_picture(BytesIO(PNG), width=Pt(10))
    p.add_run('{ementa}')
    buf = BytesIO()
    doc.save(buf)
    tipo = _tipo('Indicação')
    _template(tipo, buf.getvalue())

    p = _criar(tipo).paragraphs[0]

    assert p.text == 'Tapa-buraco'
    assert len(p._p.xpath('.//w:drawing')) == 1


@pytest.mark.django_db(transaction=False)
def test_troca_mantem_a_formatacao_em_tabela_cabecalho_e_rodape():
    doc = Document()
    alvos = [doc.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0],
             doc.sections[0].header.paragraphs[0],
             doc.sections[0].footer.paragraphs[0]]
    for p in alvos:
        p.add_run('Fixo ').bold = True
        p.add_run('{ementa}').italic = True
    buf = BytesIO()
    doc.save(buf)
    tipo = _tipo('Indicação')
    _template(tipo, buf.getvalue())

    doc = _criar(tipo)

    for p in (doc.tables[0].cell(0, 0).paragraphs[0],
              doc.sections[0].header.paragraphs[0],
              doc.sections[0].footer.paragraphs[0]):
        assert [(r.text, r.bold, r.italic) for r in p.runs] == [
            ('Fixo ', True, None), ('Tapa-buraco', None, True)]


def _operador_de_template():
    usuario = baker.make('auth.User', username='operador-template')
    usuario.user_permissions.add(Permission.objects.get(
        content_type__app_label='base', codename='change_documenttemplate'))
    return usuario


def _url_detalhe(template):
    from django.urls import reverse
    return reverse('sapl.base:documenttemplate_detail',
                   kwargs={'pk': template.pk})


def _url_salvar(template):
    from django.urls import reverse
    return reverse('sapl.base:template_variaveis_salvar',
                   kwargs={'pk': template.pk})


@pytest.mark.django_db(transaction=False)
def test_pagina_do_template_lista_as_variaveis(admin_client):
    template = _template(None, _docx('{ementa}', '{justificativa}'))

    resposta = admin_client.get(_url_detalhe(template))

    assert resposta.status_code == 200
    assert [v['codigo'] for v in resposta.context['variaveis_template']] == \
        ['ementa', 'justificativa']
    assert b'name="obrigatoria_justificativa"' in resposta.content


@pytest.mark.django_db(transaction=False)
def test_pagina_de_template_de_materia_nao_muda(admin_client):
    template = _template(None, tipo_conteudo='materia')

    resposta = admin_client.get(_url_detalhe(template))

    assert resposta.status_code == 200
    assert 'variaveis_template' not in resposta.context


@pytest.mark.django_db(transaction=False)
def test_salvar_variaveis_grava_no_template_e_avisa(client):
    client.force_login(_operador_de_template())
    template = _template(None, _docx('{ementa}', '{justificativa}'),
                         variaveis={'antiga': {'obrigatoria': True}})
    antes = MudancaTemplate.objects.count()

    resposta = client.post(_url_salvar(template), {
        'obrigatoria_justificativa': 'on',
        'ajuda_justificativa': '  Por que é necessário  '})

    assert resposta.status_code == 302
    template.refresh_from_db()
    assert template.variaveis == {
        'ementa': {'obrigatoria': False, 'ajuda': ''},
        'justificativa': {'obrigatoria': True,
                          'ajuda': 'Por que é necessário'}}
    assert MudancaTemplate.objects.count() == antes + 1


@pytest.mark.django_db(transaction=False)
def test_salvar_variaveis_exige_permissao_de_template(client):
    client.force_login(baker.make('auth.User', username='qualquer'))
    template = _template(None)

    resposta = client.post(_url_salvar(template), {})

    assert resposta.status_code == 403
