"""Converte as tabelas brutas (cabeçalho + linhas) nos registros do motor.

Reproduz as colunas calculadas da planilha: Fim mês (EOMONTH), Concat e a
Classificação buscada no DePara pelo Concat (macro Atualizar_DePara).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..excel_funcoes import como_data, como_numero, eomonth, texto_concat
from ..motor.base import Desembolso, Movimento, Recebimento, SaldoConta, Transferencia
from .definicoes import FONTES_POR_CODIGO, Fonte


@dataclass
class ResultadoFonte:
    registros: list = field(default_factory=list)
    pendentes: list[dict] = field(default_factory=list)    # linhas sem classificação
    ignoradas: int = 0                                      # linhas fora da tabela (totais, notas)
    outra_empresa: dict = field(default_factory=dict)       # código de empresa → linhas descartadas
    colunas_ausentes: list[str] = field(default_factory=list)
    linhas_lidas: int = 0


def tabela_para_dicts(valores: list[list]) -> list[dict]:
    """[[cabeçalho...], [linha...], ...] → lista de dicts; ignora linhas totalmente vazias."""
    if not valores:
        return []
    cabecalho = [str(c).strip() if c is not None else "" for c in valores[0]]
    linhas = []
    for linha in valores[1:]:
        if all(v is None or v == "" for v in linha):
            continue
        linhas.append(dict(zip(cabecalho, linha)))
    return linhas


def chave_concat(fonte: Fonte, linha: dict) -> str:
    return " - ".join(texto_concat(linha.get(c)) for c in fonte.chave)


ERROS_EXCEL = {"#N/A", "#REF!", "#VALUE!", "#NAME?", "#DIV/0!", "#NULL!", "#NUM!"}


def classificacao_valida(valor) -> str | None:
    """Classificação utilizável: vazio e erros do Excel (#N/A do DePara não preenchido) contam como pendente."""
    if valor is None:
        return None
    texto = str(valor)
    return None if not texto.strip() or texto.strip().upper() in ERROS_EXCEL else texto


def montar_depara(pares) -> dict[str, str]:
    """(concat, classificação) → dict de busca. Como o MATCH do Excel: ignora caixa
    e vale a primeira ocorrência."""
    depara: dict[str, str] = {}
    for concat, classificacao in pares:
        if concat is None or classificacao_valida(classificacao) is None:
            continue
        depara.setdefault(texto_concat(concat).casefold(), str(classificacao))
    return depara


def _inteiro(valor) -> int | None:
    if valor is None or valor == "":
        return None
    try:
        return int(float(valor))
    except (TypeError, ValueError):
        return None


COLUNAS_DE_VALOR = {"TotalLiquido", "Valor_es", "Valor_tb", "Valor_Líquido", "Saldo"}


def _vazio(valor) -> bool:
    return valor is None or (isinstance(valor, str) and not valor.strip())


def fora_da_tabela(fonte: Fonte, linha: dict) -> bool:
    """O usedRange do SharePoint traz o que estiver abaixo da tabela (linha de total, notas).
    Linha sem nenhum identificador (empresa, número, data...) não é lançamento."""
    return all(_vazio(linha.get(c)) for c in fonte.colunas if c not in COLUNAS_DE_VALOR)


def _texto(valor) -> str | None:
    return None if valor is None else str(valor)


# Coluna de empresa das tabelas que só podem ter lançamentos da própria SPE. Custos NN's (pagos
# pela holding, empresa 10) e Transferências (entre empresas, por definição) ficam de fora.
COLUNA_EMPRESA_DA_SPE = {"custos_spe": "Empresa", "saidas": "Empresa_es", "entradas": "Empresa_es",
                         "recebidas": "Empresa", "saldos": "Empresa"}


def _de_outra_obra(codigo: str, linha: dict, empresa: int | None, obra_holding: str | None) -> str | None:
    """Motivo para descartar a linha por ser de outra obra (None = é desta obra).

    As obras não compartilham dados: além das tabelas da SPE (coluna de empresa), as
    Transferências só entram quando a SPE da obra é um dos lados, e os Custos NN's (pagos pela
    holding) só com o código da obra na holding (`obra_holding`)."""
    if empresa is None:                       # sem obra (regressão da planilha): nada é filtrado
        return None
    if codigo == "transferencias":
        lados = {_inteiro(linha.get("Empresa_tb")), _inteiro(linha.get("EmpresaCred_tb"))}
        if empresa not in lados:
            return f"{_texto(linha.get('Empresa_tb')) or '?'} → {_texto(linha.get('EmpresaCred_tb')) or '?'}"
    elif codigo == "custos_nn":
        obra_linha = (_texto(linha.get("Obra")) or "").strip()
        if not obra_holding:
            return "obra sem código na holding"
        if obra_linha.casefold() != obra_holding.strip().casefold():
            return f"obra {obra_linha or '(vazia)'}"
    return None


def normalizar(codigo: str, linhas: list[dict], depara: dict[str, str],
               empresa: int | None = None, obra_holding: str | None = None) -> ResultadoFonte:
    """`empresa` = código UAU da SPE da obra: linhas com outro código de empresa (ex.: dados de
    outra obra que ficaram na consulta) são descartadas e contadas em `outra_empresa`.
    `obra_holding` = código da obra nos Custos NN's (ver _de_outra_obra)."""
    fonte = FONTES_POR_CODIGO[codigo]
    coluna_empresa = COLUNA_EMPRESA_DA_SPE.get(codigo) if empresa is not None else None
    resultado = ResultadoFonte(linhas_lidas=len(linhas))
    if linhas:
        resultado.colunas_ausentes = [c for c in fonte.colunas if c not in linhas[0]]
    if resultado.colunas_ausentes:
        return resultado

    for linha in linhas:
        if fora_da_tabela(fonte, linha):
            resultado.ignoradas += 1
            continue
        if coluna_empresa and not _vazio(linha.get(coluna_empresa)):
            codigo_empresa = _inteiro(linha[coluna_empresa])
            if codigo_empresa != empresa:
                resultado.outra_empresa[codigo_empresa] = resultado.outra_empresa.get(codigo_empresa, 0) + 1
                continue
        motivo = _de_outra_obra(codigo, linha, empresa, obra_holding)
        if motivo:
            resultado.outra_empresa[motivo] = resultado.outra_empresa.get(motivo, 0) + 1
            continue
        classificacao = concat = None
        if fonte.chave:
            concat = chave_concat(fonte, linha)
            classificacao = depara.get(concat.casefold()) or classificacao_valida(linha.get("Classificação"))
            if classificacao is None:
                resultado.pendentes.append({"concat": concat, **{c: linha.get(c) for c in fonte.colunas}})
                continue          # na planilha a linha daria #N/A; aqui fica pendente

        if codigo in ("custos_spe", "custos_nn"):
            data = como_data(linha["DataPagamento"])
            registro = Desembolso(classificacao, _texto(linha["Status"]), data, eomonth(data),
                                  como_numero(linha["TotalLiquido"]), _texto(linha.get("Fornecedor")),
                                  _texto(linha.get("Insumo")), concat)
        elif codigo in ("saidas", "entradas"):
            data = como_data(linha["Data_es"])
            registro = Movimento(classificacao, data, eomonth(data), como_numero(linha["Valor_es"]),
                                 _texto(linha.get("HistLanc_es")))
        elif codigo == "transferencias":
            data = como_data(linha["Data_tb"])
            registro = Transferencia(_inteiro(linha["Empresa_tb"]), _inteiro(linha["EmpresaCred_tb"]),
                                     eomonth(data), como_numero(linha["Valor_tb"]), data)
        elif codigo == "saldos":
            registro = SaldoConta(_inteiro(linha["Empresa"]), _texto(linha["Conta"]),
                                  como_data(linha["Data"]), como_numero(linha["Saldo"]))
        else:
            data = como_data(linha["Data_Recebimento"])
            registro = Recebimento(_inteiro(linha["CódigoCliente"]), eomonth(data),
                                   como_numero(linha["Valor_Líquido"]), data)
        resultado.registros.append(registro)
    return resultado


def _juntar(valores: dict[str, None], limite: int = 3) -> str | None:
    """Textos distintos na ordem em que apareceram, no máximo `limite` (o resto vira "+n")."""
    textos = list(valores)
    if not textos:
        return None
    return " · ".join(textos[:limite]) + (f" (+{len(textos) - limite})" if len(textos) > limite else "")


def listar_processos(codigo: str, linhas: list[dict], depara: dict[str, str],
                     empresa: int | None = None, obra_holding: str | None = None) -> list[dict]:
    """Processos de uma fonte de custos: uma linha por chave do DePara (o que se classifica), com o
    valor somado dos lançamentos, a classificação atual (DePara ou coluna da planilha) e as
    pendências. Usa os mesmos filtros de obra do `normalizar`; o que ele deixa de fora, fica fora."""
    fonte = FONTES_POR_CODIGO[codigo]
    if not fonte.chave or (linhas and any(c not in linhas[0] for c in fonte.colunas)):
        return []
    coluna_empresa = COLUNA_EMPRESA_DA_SPE.get(codigo) if empresa is not None else None
    grupos: dict[str, dict] = {}
    for linha in linhas:
        if fora_da_tabela(fonte, linha):
            continue
        if coluna_empresa and not _vazio(linha.get(coluna_empresa)) and _inteiro(linha[coluna_empresa]) != empresa:
            continue
        if _de_outra_obra(codigo, linha, empresa, obra_holding):
            continue
        concat = chave_concat(fonte, linha)
        grupo = grupos.get(concat)
        if grupo is None:
            classificacao, origem = depara.get(concat.casefold()), "depara"
            if classificacao is None:
                classificacao, origem = classificacao_valida(linha.get("Classificação")), "planilha"
            grupo = grupos[concat] = {
                "concat": concat, "processo": texto_concat(linha.get("NProcesso")),
                "documento": texto_concat(linha.get("DocFiscal")) or None, "data": None, "valor": 0.0,
                "linhas": 0, "status": set(), "fornecedores": {}, "descricoes": {},
                "classificacao": classificacao, "origem": origem if classificacao else None}
        data = como_data(linha["DataPagamento"])
        if data and (grupo["data"] is None or data > grupo["data"]):
            grupo["data"] = data
        grupo["valor"] += como_numero(linha["TotalLiquido"])
        grupo["linhas"] += 1
        if not _vazio(linha.get("Status")):
            grupo["status"].add(str(linha["Status"]).strip())
        for chave, coluna in (("fornecedores", "Fornecedor"), ("descricoes", "Insumo")):
            if not _vazio(linha.get(coluna)):
                grupo[chave][str(linha[coluna]).strip()] = None

    processos = []
    for g in grupos.values():
        status = g.pop("status")
        g["status"] = next(iter(status)) if len(status) == 1 else ("Misto" if status else None)
        g["fornecedor"], g["descricao"] = _juntar(g.pop("fornecedores")), _juntar(g.pop("descricoes"), 2)
        g["valor"] = round(g["valor"], 2)
        g["data"] = g["data"].isoformat() if g["data"] else None
        processos.append(g)
    processos.sort(key=lambda p: (p["data"] or "", p["concat"]), reverse=True)
    return processos
