"""Processos: importação do relatório "Contas Pagas" (PDF), listagem e classificação nas rubricas da obra."""
from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from backend.app import auth
from backend.app.config import RAIZ_PROJETO
from backend.app.db import Banco
from backend.app.fontes.relatorio_pdf import ErroRelatorio, interpretar_texto, ler_relatorio, para_tabela
from backend.app.main import criar_app
from backend.app.servicos import Servico

PDF = RAIZ_PROJETO / "Conficon" / "Relatório de Custos" / "Relatorio de contas pagas.pdf"
pytestmark = pytest.mark.skipif(not PDF.exists(), reason="relatório de exemplo ausente")
TOTAL_RELATORIO = 5018410.03
LANCAMENTOS = 936


@pytest.fixture(scope="module")
def pdf() -> bytes:
    return PDF.read_bytes()


@pytest.fixture()
def ambiente(tmp_path):
    servico = Servico(Banco(tmp_path / "teste.sqlite3"), admin=auth.AdminLocal())
    servico.inicializar()
    ids = {login: servico.criar_usuario(f"{login}@joy.test", login, perfil, None, None)
           for login, perfil in {"edu.adm": "admin", "ana.mkt": "mkt"}.items()}
    app = criar_app(servico=servico, verificador=auth.VerificadorLocal(), login_ativo=True)
    cliente = lambda login: _cliente(app, ids[login])
    adm = cliente("edu.adm")
    assert adm.post("/api/obras", json={"codigo": "conficon", "nome": "Conficon", "modelo": "custos"}).status_code == 200
    return {"servico": servico, "adm": adm, "mkt": cliente("ana.mkt")}


def _cliente(app, usuario_id) -> TestClient:
    c = TestClient(app)
    c.headers["Authorization"] = f"Bearer {auth.PREFIXO_TOKEN_LOCAL}{usuario_id}"
    return c


def enviar(cliente, pdf: bytes, confirmar: bool, obra="conficon"):
    return cliente.post(f"/api/obras/{obra}/importacoes/custos-pdf",
                        json={"nome_arquivo": "contas.pdf", "pdf_base64": base64.b64encode(pdf).decode(),
                              "confirmar": confirmar})


# ------------------------------------------------------------------------ leitor
def test_leitor_fecha_com_os_totais_do_relatorio(pdf):
    r = ler_relatorio(pdf)
    assert len(r.lancamentos) == LANCAMENTOS
    assert r.total_lido == r.total_relatorio == TOTAL_RELATORIO
    assert r.conferido and not r.divergencias and not r.problemas
    assert list(r.empresas) == [102]
    tabela = para_tabela(r)
    assert len(tabela) == LANCAMENTOS + 1
    chaves = {(l[0], l[1], l[2]) for l in tabela[1:]}
    assert len(chaves) == LANCAMENTOS                       # Empresa + Obra + NProcesso não repetem


def test_leitor_nao_deixa_passar_linha_perdida(pdf):
    """Se uma linha some, a soma deixa de fechar com o "Total do dia" e o relatório não é conferido."""
    from pypdf import PdfReader
    import io
    texto = "\n".join(p.extract_text(extraction_mode="layout") for p in PdfReader(io.BytesIO(pdf)).pages)
    linhas = texto.splitlines()
    i = next(n for n, l in enumerate(linhas) if "IOF INTER" in l)
    del linhas[i]
    r = interpretar_texto("\n".join(linhas))
    assert not r.conferido and r.divergencias


def test_leitor_recusa_arquivos_que_nao_sao_o_relatorio():
    with pytest.raises(ErroRelatorio, match="PDF"):
        ler_relatorio(b"isto nao e um pdf")


# ------------------------------------------------------------------------ importação
def test_previa_nao_grava_nada(ambiente, pdf):
    r = enviar(ambiente["adm"], pdf, confirmar=False)
    assert r.status_code == 200
    d = r.json()
    assert d["confirmado"] is False and d["conferido"] and d["lancamentos"] == LANCAMENTOS
    assert d["valor_lido"] == TOTAL_RELATORIO and d["pendentes"] == LANCAMENTOS and d["anterior"] is None
    assert ambiente["servico"].banco.um("SELECT 1 FROM cargas WHERE obra = 'conficon'") is None


def test_importacao_cria_carga_e_define_a_spe(ambiente, pdf):
    r = enviar(ambiente["adm"], pdf, confirmar=True)
    assert r.status_code == 200 and r.json()["confirmado"]
    carga = ambiente["servico"].banco.um("SELECT origem, linhas, status FROM cargas WHERE obra = 'conficon'")
    assert (carga["origem"], carga["linhas"], carga["status"]) == ("pdf", LANCAMENTOS, "ok")
    obra = next(o for o in ambiente["adm"].get("/api/obras").json() if o["codigo"] == "conficon")
    assert obra["empresa_spe"] == 102
    p = ambiente["adm"].get("/api/obras/conficon/processos").json()
    custos = next(f for f in p["fontes"] if f["codigo"] == "custos_spe")
    assert len(custos["processos"]) == LANCAMENTOS and custos["origem"] == "pdf"
    assert round(sum(x["valor"] for x in custos["processos"]), 2) == TOTAL_RELATORIO
    assert all(x["classificacao"] is None for x in custos["processos"])


def test_reimportar_substitui_e_mantem_classificacao(ambiente, pdf):
    adm = ambiente["adm"]
    enviar(adm, pdf, confirmar=True)
    custos = lambda: next(f for f in adm.get("/api/obras/conficon/processos").json()["fontes"] if f["codigo"] == "custos_spe")
    rubrica = adm.get("/api/obras/conficon/processos").json()["rubricas"][0]
    alvo = custos()["processos"][0]["concat"]
    assert adm.post("/api/obras/conficon/fontes/custos_spe/classificar-lote",
                    json={"concats": [alvo], "classificacao": rubrica}).json() == {"classificados": 1}
    previa = enviar(adm, pdf, confirmar=False).json()
    assert previa["anterior"]["linhas"] == LANCAMENTOS and previa["novos"] == 0 and previa["classificados"] == 1
    enviar(adm, pdf, confirmar=True)
    processos = custos()["processos"]
    assert len(processos) == LANCAMENTOS                       # substituiu, não duplicou
    assert next(p for p in processos if p["concat"] == alvo)["classificacao"] == rubrica


def test_importacao_recusa_empresa_diferente_da_spe(ambiente, pdf):
    ambiente["adm"].post("/api/obras", json={"codigo": "conficon", "nome": "Conficon", "empresa_spe": 55})
    r = enviar(ambiente["adm"], pdf, confirmar=True)
    assert r.status_code == 422 and "102" in r.json()["detail"]


def test_importacao_so_para_obra_sem_arquivo_no_sharepoint(ambiente, pdf):
    ambiente["adm"].post("/api/obras", json={"codigo": "com-graph", "nome": "Com Graph", "graph_item_id": "ITEM"})
    assert enviar(ambiente["adm"], pdf, True, obra="com-graph").status_code == 422
    assert enviar(ambiente["adm"], b"lixo", False).status_code == 422


def test_importacao_exige_permissao(ambiente, pdf):
    assert enviar(ambiente["mkt"], pdf, False).status_code == 403


# ------------------------------------------------------------------------ classificação
def test_classificacao_so_nas_rubricas_da_viabilidade(ambiente, pdf):
    adm = ambiente["adm"]
    enviar(adm, pdf, confirmar=True)
    dados = adm.get("/api/obras/conficon/processos").json()
    concats = [p["concat"] for p in dados["fontes"][0]["processos"][:3]]
    rota = "/api/obras/conficon/fontes/custos_spe/classificar-lote"
    assert adm.post(rota, json={"concats": concats, "classificacao": "Rubrica inventada"}).status_code == 422
    assert adm.post(rota, json={"concats": [], "classificacao": dados["rubricas"][0]}).status_code == 422
    assert adm.post(rota, json={"concats": ["nao existe"], "classificacao": dados["rubricas"][0]}).status_code == 422
    r = adm.post(rota, json={"concats": concats, "classificacao": dados["rubricas"][1].upper()})
    assert r.json() == {"classificados": 3}                    # caixa não importa; grava o nome oficial
    depois = adm.get("/api/obras/conficon/processos").json()["fontes"][0]["processos"]
    assert {p["classificacao"] for p in depois if p["concat"] in concats} == {dados["rubricas"][1]}
    assert adm.post("/api/obras/conficon/fontes/saldos/classificar-lote",
                    json={"concats": concats, "classificacao": dados["rubricas"][0]}).status_code == 422


def test_classificado_entra_no_calculo_do_resumo(ambiente, pdf):
    adm = ambiente["adm"]
    enviar(adm, pdf, confirmar=True)
    dados = adm.get("/api/obras/conficon/processos").json()
    todos = [p for p in dados["fontes"][0]["processos"]]
    rubrica = dados["rubricas"][0]
    adm.post("/api/obras/conficon/fontes/custos_spe/classificar-lote",
             json={"concats": [p["concat"] for p in todos], "classificacao": rubrica})
    resumo = adm.get("/api/obras/conficon/resumo?data=2026-12-09").json()
    consumo = resumo["custos"]["consumo"]["total"]
    assert round(consumo["realizado"], 2) == TOTAL_RELATORIO


def test_classificar_exige_permissao(ambiente, pdf):
    enviar(ambiente["adm"], pdf, confirmar=True)
    r = ambiente["mkt"].post("/api/obras/conficon/fontes/custos_spe/classificar-lote",
                             json={"concats": ["x"], "classificacao": "y"})
    assert r.status_code == 403
