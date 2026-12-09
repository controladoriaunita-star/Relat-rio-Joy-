"""Leitura do relatório "Contas Pagas (por Data)" do Sienge/Starian (PDF).

Obras sem base no ERP da Joy+ (hoje a Conficon) recebem os custos nesse relatório. O texto do
PDF é lido em modo "layout" (pypdf), que mantém as colunas; cada lançamento vira uma linha da
tabela `Custos SPE` (mesmas colunas do SharePoint), e o resto do app, inclusive a classificação
pelo DePara, funciona sem mudança.

O relatório traz os próprios totais (por dia e geral). A leitura só fica "conferida" quando a
soma dos lançamentos lidos fecha com eles; uma linha perdida ou mal lida não passa em silêncio.
"""
from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime

TOLERANCIA = 0.005
STATUS_PAGO = "Pago"          # o relatório só traz contas já pagas

# Colunas da tabela gerada: as de `Custos SPE` que o cálculo usa, mais o que ajuda a consulta.
COLUNAS_TABELA = ["Empresa", "Obra", "NProcesso", "DataPagamento", "TotalLiquido", "Status", "Fornecedor",
                  "Insumo", "CodCredor", "Documento", "Vencimento", "ValorBaixa", "Acrescimo", "Desconto"]

_NUM = r"-?[\d.]+,\d{2}"
_DATA = r"\d{2}/\d{2}/\d{4}"
# Fim da linha de um lançamento: vencimento, sequência (vazia nos movimentos), valor da baixa
# (com "T" colado), acréscimo, desconto e líquido.
_CAUDA = re.compile(rf"(?P<venc>{_DATA})\s+(?:(?P<seq>\d+)\s+)?(?P<baixa>{_NUM})T?\s+(?P<acr>{_NUM})\s+"
                    rf"(?P<desc>{_NUM})\s+(?P<liq>{_NUM})\s*$")
_TOTAL = re.compile(rf"(?P<rotulo>Total (?:do dia|do mês|da empresa|do grupo de empresa|geral))\s+"
                    rf"(?P<baixa>{_NUM})\s+(?P<acr>{_NUM})\s+(?P<desc>{_NUM})\s+(?P<liq>{_NUM})\s*$")
_BAIXA = re.compile(rf"Data da baixa\s+(?P<data>{_DATA})")
_EMPRESA = re.compile(r"^\s{4,}Empresa\s+(?P<cod>\d+)\s*-\s*(?P<nome>.+?)\s*$")
_PERIODO = re.compile(rf"^\s{{4,}}Período\s+(?P<ini>{_DATA})\s+a\s+(?P<fim>{_DATA})")
_OBRA = re.compile(r"^\s{4,}Obra\s+(?P<obra>.+?)\s*$")
_LANCAMENTO = re.compile(r"^\d+(?:/\d+)?$")
_COLUNAS = re.compile(r"\s{2,}")


class ErroRelatorio(ValueError):
    """O arquivo não pôde ser lido como o relatório de contas pagas."""


@dataclass
class Lancamento:
    empresa: int
    empresa_nome: str
    obra: str
    data_baixa: date
    credor: str                  # nos movimentos (IOF, IR...) é a descrição do lançamento
    cod_credor: int | None
    documento: str
    lancamento: str              # "número/parcela" (ex.: 1880/1) ou só o número nos movimentos
    quantidade: int | None
    vencimento: date | None
    valor_baixa: float
    acrescimo: float
    desconto: float
    liquido: float


@dataclass
class Relatorio:
    lancamentos: list[Lancamento] = field(default_factory=list)
    empresas: dict[int, str] = field(default_factory=dict)
    obras: list[str] = field(default_factory=list)
    periodo: tuple[date | None, date | None] = (None, None)
    total_relatorio: float | None = None          # "Total geral" impresso no relatório
    divergencias: list[dict] = field(default_factory=list)   # dias em que a soma lida não fecha
    problemas: list[str] = field(default_factory=list)       # linhas que não foram reconhecidas
    paginas: int = 0

    @property
    def total_lido(self) -> float:
        return round(math.fsum(l.liquido for l in self.lancamentos), 2)

    @property
    def conferido(self) -> bool:
        return (bool(self.lancamentos) and self.total_relatorio is not None
                and abs(self.total_lido - self.total_relatorio) < TOLERANCIA
                and not self.divergencias and not self.problemas)


def _numero(texto: str) -> float:
    return float(texto.replace(".", "").replace(",", "."))


def _data(texto: str) -> date:
    return datetime.strptime(texto, "%d/%m/%Y").date()


def _recuo(linha: str) -> int:
    return len(linha) - len(linha.lstrip())


def interpretar_texto(texto: str, paginas: int = 0) -> Relatorio:
    """Texto do PDF (modo layout) → lançamentos e totais do relatório."""
    relatorio = Relatorio(paginas=paginas)
    empresa = empresa_nome = obra = ""
    empresa_cod = 0
    data_baixa: date | None = None
    soma_do_dia = 0.0
    atual: dict | None = None        # lançamento em montagem (as linhas de continuação completam credor e documento)

    def fechar() -> None:
        nonlocal atual
        if atual is None:
            return
        relatorio.lancamentos.append(Lancamento(
            empresa=atual["empresa"], empresa_nome=atual["empresa_nome"], obra=atual["obra"],
            data_baixa=atual["data_baixa"], credor=" ".join(atual["credor"]), cod_credor=atual["cod"],
            documento=" ".join(atual["documento"]), lancamento=atual["lancamento"], quantidade=atual["qt"],
            vencimento=atual["venc"], valor_baixa=atual["baixa"], acrescimo=atual["acr"],
            desconto=atual["desc"], liquido=atual["liq"]))
        atual = None

    for linha in texto.splitlines():
        if not linha.strip() or "SIENGE / STARIAN" in linha or "Contas Pagas (por Data)" in linha:
            continue
        if (m := _EMPRESA.match(linha)):
            fechar()
            empresa_cod, empresa_nome = int(m["cod"]), m["nome"]
            relatorio.empresas.setdefault(empresa_cod, empresa_nome)
            continue
        if (m := _PERIODO.match(linha)):
            fechar()
            relatorio.periodo = (_data(m["ini"]), _data(m["fim"]))
            continue
        if (m := _OBRA.match(linha)):
            fechar()
            obra = m["obra"]
            if obra not in relatorio.obras:
                relatorio.obras.append(obra)
            continue
        if linha.lstrip().startswith("Credor") and "Cd. cred" in linha:       # cabeçalho repetido em cada página
            fechar()
            continue
        if (m := _BAIXA.search(linha)):
            fechar()
            data_baixa = _data(m["data"])
            continue
        if (m := _TOTAL.search(linha)):
            fechar()
            liquido = _numero(m["liq"])
            if m["rotulo"] == "Total do dia":
                if abs(round(soma_do_dia, 2) - liquido) >= TOLERANCIA:
                    relatorio.divergencias.append({"data": data_baixa.isoformat() if data_baixa else None,
                                                   "lido": round(soma_do_dia, 2), "relatorio": liquido})
                soma_do_dia = 0.0
            elif m["rotulo"] == "Total geral":
                relatorio.total_relatorio = liquido
            continue
        if (m := _CAUDA.search(linha)):
            fechar()
            partes = _COLUNAS.split(linha[:m.start()].strip())
            registro = _registro(partes)
            if registro is None or data_baixa is None or not empresa_cod:
                relatorio.problemas.append(f"Linha não reconhecida: {linha.strip()[:140]}")
                continue
            liquido = _numero(m["liq"])
            soma_do_dia += liquido
            atual = {**registro, "recuo": _recuo(linha), "empresa": empresa_cod, "empresa_nome": empresa_nome,
                     "obra": obra, "data_baixa": data_baixa, "venc": _data(m["venc"]),
                     "baixa": _numero(m["baixa"]), "acr": _numero(m["acr"]), "desc": _numero(m["desc"]),
                     "liq": liquido}
            continue
        if atual is not None:
            # Continuação: o nome do credor quebra na própria coluna; o documento, na dele (mais à direita).
            coluna = "credor" if abs(_recuo(linha) - atual["recuo"]) <= 3 else "documento"
            atual[coluna].append(linha.strip())
    fechar()
    return relatorio


def _registro(partes: list[str]) -> dict | None:
    """Colunas à esquerda dos valores: credor, código, documento, lançamento e quantidade
    (com credor) ou só descrição, documento e lançamento (movimentos como IOF e IR)."""
    if len(partes) == 5 and partes[1].isdigit() and _LANCAMENTO.match(partes[3]) and partes[4].isdigit():
        credor, cod, documento, lancamento, qt = partes[0], int(partes[1]), partes[2], partes[3], int(partes[4])
    elif len(partes) == 4 and partes[1].isdigit() and _LANCAMENTO.match(partes[3]):
        credor, cod, documento, lancamento, qt = partes[0], int(partes[1]), partes[2], partes[3], None
    elif len(partes) == 3 and _LANCAMENTO.match(partes[2]):
        credor, cod, documento, lancamento, qt = partes[0], None, partes[1], partes[2], None
    else:
        return None
    return {"credor": [credor], "cod": cod, "documento": [documento], "lancamento": lancamento, "qt": qt}


def ler_relatorio(conteudo: bytes) -> Relatorio:
    """PDF (bytes) → Relatorio. Levanta ErroRelatorio com a causa em português."""
    from pypdf import PdfReader                # só aqui: as demais rotas não pagam o import
    try:
        leitor = PdfReader(io.BytesIO(conteudo))
        if leitor.is_encrypted:
            raise ErroRelatorio("O PDF está protegido por senha. Exporte o relatório de novo, sem senha.")
        textos = [pagina.extract_text(extraction_mode="layout") or "" for pagina in leitor.pages]
    except ErroRelatorio:
        raise
    except Exception as erro:                  # noqa: BLE001 — pypdf levanta vários tipos de erro de leitura
        raise ErroRelatorio("Não foi possível abrir o arquivo como PDF.") from erro
    texto = "\n".join(textos)
    if "Contas Pagas" not in texto:
        raise ErroRelatorio('O arquivo não é o relatório "Contas Pagas (por Data)" do Sienge. '
                            "Se o PDF for uma imagem escaneada, exporte-o de novo direto do sistema.")
    relatorio = interpretar_texto(texto, paginas=len(textos))
    if not relatorio.lancamentos:
        raise ErroRelatorio("Nenhum lançamento foi encontrado no relatório.")
    return relatorio


def para_tabela(relatorio: Relatorio) -> list[list]:
    """Cabeçalho + linhas no formato das cargas de `Custos SPE` (datas em ISO)."""
    linhas = [[l.empresa, l.obra, l.lancamento, l.data_baixa.isoformat(), l.liquido, STATUS_PAGO, l.credor,
               l.documento, l.cod_credor, l.documento, l.vencimento.isoformat() if l.vencimento else None,
               l.valor_baixa, l.acrescimo, l.desconto] for l in relatorio.lancamentos]
    return [COLUNAS_TABELA, *linhas]
