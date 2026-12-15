"""
Variáveis (marcações entre chaves) dos templates de documento.

Não há lista de variáveis: as variáveis de um template são as marcações que
estão no `.docx` dele, no formato que o SAPL já usa (`{ementa}`, `{data}`). O
que é obrigatório e o texto de ajuda são configurados na página do próprio
template (`DocumentTemplate.variaveis`) — como o template já é por tipo, a
obrigatoriedade por tipo vem junto. Variável nova = escrever a marcação no
arquivo; nada disso pede desenvolvimento (AB#1613).

Este módulo só lê o `.docx` e monta essa visão; quem expõe é a integração.
"""
import re

# As que o próprio SAPL troca ao abrir o documento no OnlyOffice
# (`utils_template.criar_documento_com_template`). As demais quem preenche é a
# plataforma que gera o documento; na tela do SAPL saem em branco.
PREENCHIDAS_PELO_SAPL = ('titulo', 'ementa', 'descricao', 'tipo', 'data')

ORIGEM_SAPL = 'sapl'
ORIGEM_PLATAFORMA = 'plataforma'

# Só identificador simples: chave com espaço ou pontuação dentro é texto, não
# marcação.
MARCACAO = re.compile(r'\{([A-Za-z_][A-Za-z0-9_]*)\}')

_PARTES_COM_TEXTO = re.compile(
    r'^/word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml$')


def paragrafos(documento):
    """Texto de cada parágrafo do corpo, cabeçalhos, rodapés e notas de um
    `docx.Document`.

    Lê o XML direto, parágrafo a parágrafo: o Word quebra uma marcação em
    vários runs ("{", "ementa", "}") e só o texto juntado do parágrafo a
    mostra inteira. Tabelas, tabelas aninhadas e caixas de texto entram de
    graça, porque também são `w:p`.
    """
    from docx.oxml.ns import qn

    w_p, w_t = qn('w:p'), qn('w:t')
    for parte in documento.part.package.iter_parts():
        if not _PARTES_COM_TEXTO.match(str(parte.partname)):
            continue
        elemento = getattr(parte, 'element', None)
        if elemento is None:
            continue
        for paragrafo in elemento.iter(w_p):
            yield ''.join(t.text or '' for t in paragrafo.iter(w_t))


def marcacoes_do_documento(documento):
    """Marcações de um `docx.Document`, na ordem em que aparecem, sem repetir."""
    vistas = []
    for texto in paragrafos(documento):
        for codigo in MARCACAO.findall(texto):
            if codigo not in vistas:
                vistas.append(codigo)
    return vistas


def marcacoes_do_docx(arquivo):
    """Marcações de um `.docx` (caminho ou arquivo binário aberto)."""
    from docx import Document
    return marcacoes_do_documento(Document(arquivo))


def marcacoes_do_template(template):
    """Marcações do arquivo de um `DocumentTemplate`. Lista vazia se não há
    arquivo; a exceção de leitura sobe para quem chamou decidir."""
    if not template.arquivo:
        return []
    template.arquivo.open('rb')
    try:
        return marcacoes_do_docx(template.arquivo)
    finally:
        template.arquivo.close()


def rotulo(codigo):
    """`nome_vereador` -> `Nome vereador`."""
    return codigo.replace('_', ' ').strip().capitalize()


def variaveis(template, marcacoes):
    """Cada marcação do arquivo com a configuração do template.

    Marcação sem configuração vale como opcional e sem ajuda: subir um arquivo
    com marcação nova nunca quebra nada, só aparece na tabela para a Câmara
    configurar.
    """
    config = template.variaveis or {}
    resultado = []
    for codigo in marcacoes:
        item = config.get(codigo) or {}
        resultado.append({
            'codigo': codigo,
            'rotulo': rotulo(codigo),
            'ajuda': item.get('ajuda') or '',
            'obrigatoria': bool(item.get('obrigatoria')),
            'origem': (ORIGEM_SAPL if codigo in PREENCHIDAS_PELO_SAPL
                       else ORIGEM_PLATAFORMA),
        })
    return resultado
