"""Testes ponta a ponta da API REST: sessão, permissões, projeção, fontes e saldos.

Usa um banco temporário carregado a partir da planilha (mesma carga inicial da produção).
"""
from __future__ import annotations

import json
import math

import openpyxl
import pytest
from fastapi.testclient import TestClient

from backend.app import auth
from backend.app.catalogo import PERMISSOES
from backend.app.obras import OBRAS_PADRAO
from backend.app.db import Banco
from backend.app.fontes.graph import ErroGraph
from backend.app.main import criar_app
from backend.app.servicos import Servico

ARQUIVO_EXCEL = OBRAS_PADRAO[0].caminho_excel          # Evans
pytestmark = pytest.mark.skipif(not ARQUIVO_EXCEL.exists(), reason="planilha de referência ausente")
HOJE = "2026-10-16"
USUARIOS = {"ana.mkt": "mkt", "caio.proj": "proj", "dora.dir": "diretor", "edu.adm": "admin"}


class GraphFalso:
    """Simula o Graph sem permissão (situação atual do app no Entra ID)."""

    @staticmethod
    def configurado():
        return True

    def listar_pasta(self, pasta):
        return [{"id": "ITEM-EVANS", "nome": "BD´s_JOY_EVANS.xlsx", "alterado_em": "2026-11-03T14:17:38Z"},
                {"id": "ITEM-NOVO", "nome": "BD´s_JOY_NOVA.xlsx", "alterado_em": "2026-11-20T10:00:00Z"}]

    def ler_aba(self, item, aba):
        raise ErroGraph("Acesso negado pelo SharePoint.")


@pytest.fixture(scope="module")
def ambiente(tmp_path_factory):
    banco = Banco(tmp_path_factory.mktemp("dados") / "teste.sqlite3")
    servico = Servico(banco, graph=GraphFalso(), admin=auth.AdminLocal())
    servico.inicializar()
    relatorio = servico.obra("evans").migrar_do_excel()
    ids = {login: servico.criar_usuario(f"{login}@joy.test", login, perfil, None, None)
           for login, perfil in USUARIOS.items()}
    # O verificador local troca o JWT do Supabase nos testes ("local:<usuario_id>").
    app = criar_app(servico=servico, verificador=auth.VerificadorLocal(), login_ativo=True)
    return {"app": app, "servico": servico, "relatorio": relatorio, "ids": ids,
            "excel": openpyxl.load_workbook(ARQUIVO_EXCEL, data_only=True)}


def cliente(ambiente, login: str | None = None) -> TestClient:
    c = TestClient(ambiente["app"])
    if login:
        usuario_id = ambiente["ids"].get(login, login)
        c.headers["Authorization"] = f"Bearer {auth.PREFIXO_TOKEN_LOCAL}{usuario_id}"
    return c


def linha_id(ambiente, nome: str) -> int:
    return ambiente["servico"].banco.um("SELECT l.id FROM linhas_projecao l JOIN setores s ON s.id = l.setor_id "
                                        "WHERE s.obra = 'evans' AND l.nome = ?", nome)["id"]


# ------------------------------------------------------------------------ sessão
def test_sem_token_bloqueia(ambiente):
    assert cliente(ambiente).get("/api/obras/evans/resumo").status_code == 401


def test_token_de_usuario_sem_perfil(ambiente):
    assert cliente(ambiente, "desconhecido").get("/api/eu").status_code == 401


def test_perfil(ambiente):
    eu = cliente(ambiente, "ana.mkt").get("/api/eu").json()
    assert eu["perfil"] == "mkt" and eu["perfil_nome"] == "Marketing"
    assert eu["permissoes"]["apis.ver"] is False


def test_setor_ve_somente_a_projecao(ambiente):
    c = cliente(ambiente, "ana.mkt")
    eu = c.get("/api/eu").json()["permissoes"]
    assert eu["projecao.ver"] and not (eu["resumo.ver"] or eu["dashboards.ver"] or eu["painel.ver"] or eu["apis.ver"])
    for rota in ("/api/obras/evans/resumo", "/api/obras/evans/painel", "/api/obras/evans/parametros", "/api/obras/evans/fontes"):
        assert c.get(f"{rota}?data={HOJE}").status_code == 403, rota
    assert c.get(f"/api/obras/evans/projecao?data={HOJE}").status_code == 200
    for login in ("dora.dir", "edu.adm"):
        assert cliente(ambiente, login).get(f"/api/obras/evans/resumo?data={HOJE}").status_code == 200


def test_papeis_e_permissoes_padrao(ambiente):
    matriz = cliente(ambiente, "edu.adm").get("/api/permissoes").json()
    papeis = {p["key"]: set(p["permissoes"]) for p in matriz["papeis"]}
    assert papeis["admin"] == set(PERMISSOES)
    assert papeis["diretor"] == set(PERMISSOES) - {"setores.gerenciar", "usuarios.gerenciar", "obras.gerenciar"}
    assert papeis["mkt"] == papeis["proj"] == papeis["inc"] == {"projecao.ver"}
    assert cliente(ambiente, "dora.dir").get("/api/permissoes").status_code == 403


def test_conceder_permissao_a_um_setor(ambiente):
    adm = cliente(ambiente, "edu.adm")
    conceder = lambda valor: adm.put("/api/permissoes", json={"papel": "proj", "permissao": "painel.ver",
                                                               "concedida": valor})
    try:
        assert conceder(True).status_code == 200
        assert cliente(ambiente, "caio.proj").get(f"/api/obras/evans/painel?data={HOJE}").status_code == 200
        assert cliente(ambiente, "ana.mkt").get(f"/api/obras/evans/painel?data={HOJE}").status_code == 403
    finally:
        assert conceder(False).status_code == 200
    assert cliente(ambiente, "caio.proj").get(f"/api/obras/evans/painel?data={HOJE}").status_code == 403
    assert adm.put("/api/permissoes", json={"papel": "admin", "permissao": "resumo.ver",
                                            "concedida": False}).status_code == 422


def test_usuario_sem_papel_nao_entra(ambiente):
    banco = ambiente["servico"].banco
    usuario_id = ambiente["ids"]["ana.mkt"]
    with banco.transacao() as con:
        con.execute("DELETE FROM user_roles WHERE user_id = ?", (usuario_id,))
    try:
        assert cliente(ambiente, "ana.mkt").get("/api/eu").status_code == 401
    finally:
        auth.registrar_usuario(banco, usuario_id, "ana.mkt@joy.test", "ana.mkt", "mkt")


def test_config_publica_nao_exige_login(ambiente):
    assert cliente(ambiente).get("/api/config").json()["modo"] == "local"


# ------------------------------------------------------------------------ cálculo
def test_resumo_realizado_igual_planilha(ambiente):
    """Colunas que vêm das fontes (não da projeção) batem com o Excel via API."""
    resumo = cliente(ambiente, "dora.dir").get(f"/api/obras/evans/resumo?data={HOJE}").json()
    excel = ambiente["excel"]["Resumo"]
    for linha in resumo["linhas"]:
        r = linha["linha_excel"]
        if "pago_ate" in linha:   # H + J: saídas do mês passam de H para J (correção aprovada)
            esperado = (excel[f"H{r}"].value or 0) + (excel[f"J{r}"].value or 0)
            assert math.isclose(linha["pago_ate"] + linha["pago_mes"], esperado, abs_tol=0.005), linha["rubrica"]
        assert math.isclose(linha["a_pagar"], excel[f"L{r}"].value or 0, abs_tol=0.005), linha["rubrica"]
    assert math.isclose(resumo["aporte_mes"]["saldo_anterior"], excel["Z5"].value, abs_tol=0.005)
    a, c = resumo["aporte_mes"], resumo["conta"]
    assert math.isclose(c["saldo_final"], a["saldo_anterior"] + a["receita_mes"] + a["aporte_total"]
                        - a["custo_mes"])
    assert c["saldo_final"] >= a["caixa_minimo"] - 0.005


def test_painel_serializa(ambiente):
    painel = cliente(ambiente, "dora.dir").get(f"/api/obras/evans/painel?data={HOJE}").json()
    assert len(painel["meses"]) == 84
    assert set(painel["conciliacao"]) == {"mes", "saldo_painel", "saldo_banco", "diferenca"}
    terreno = next(l for l in painel["linhas"] if l["linha_excel"] == 43)
    assert math.isclose(terreno["H"], ambiente["excel"]["Painel"]["H43"].value, abs_tol=0.005)


# ------------------------------------------------------------------------ projeção
def test_migracao_projecao_sem_duplicidade(ambiente):
    projecao = ambiente["relatorio"]["projecao"]
    assert projecao["importados"] > 0
    linhas = ambiente["servico"].banco.todos("SELECT linha_id, mes, COUNT(*) n FROM projecoes "
                                             "GROUP BY linha_id, mes HAVING n > 1")
    assert linhas == []


def test_setor_edita_somente_suas_linhas(ambiente):
    c = cliente(ambiente, "ana.mkt")
    ok = c.put(f"/api/obras/evans/projecao?data={HOJE}",
               json=[{"linha_id": linha_id(ambiente, "Marketing"), "mes": "2027-03-31", "valor": 1234.5}])
    assert ok.status_code == 200
    negado = c.put(f"/api/obras/evans/projecao?data={HOJE}",
                   json=[{"linha_id": linha_id(ambiente, "ARQUITETURA | RSA"), "mes": "2027-03-31",
                          "valor": 10}])
    assert negado.status_code == 422 and "permissão" in negado.json()["detail"]


def test_mes_passado_bloqueado_para_setor(ambiente):
    item = [{"linha_id": linha_id(ambiente, "Marketing"), "mes": "2026-09-30", "valor": 5}]
    assert cliente(ambiente, "ana.mkt").put(f"/api/obras/evans/projecao?data={HOJE}", json=item).status_code == 422
    assert cliente(ambiente, "dora.dir").put(f"/api/obras/evans/projecao?data={HOJE}", json=item).status_code == 200
    item[0]["valor"] = 0      # zerar remove a projeção
    assert cliente(ambiente, "dora.dir").put(f"/api/obras/evans/projecao?data={HOJE}", json=item).status_code == 200


def test_mes_invalido(ambiente):
    item = [{"linha_id": linha_id(ambiente, "Marketing"), "mes": "2027-03-15", "valor": 5}]
    assert cliente(ambiente, "ana.mkt").put(f"/api/obras/evans/projecao?data={HOJE}", json=item).status_code == 422


def test_projecao_alimenta_resumo_e_painel(ambiente):
    c, leitor = cliente(ambiente, "caio.proj"), cliente(ambiente, "dora.dir")
    rubrica = "Projetos"
    antes_r = next(l for l in leitor.get(f"/api/obras/evans/resumo?data={HOJE}").json()["linhas"] if l["rubrica"] == rubrica)
    antes_p = next(l for l in leitor.get(f"/api/obras/evans/painel?data={HOJE}").json()["linhas"] if l["rotulo"] == rubrica)
    c.put(f"/api/obras/evans/projecao?data={HOJE}",
          json=[{"linha_id": linha_id(ambiente, "LAUDOS | C23"), "mes": "2026-11-30", "valor": 1000},
                {"linha_id": linha_id(ambiente, "LAUDOS | C23"), "mes": "2026-10-31", "valor": 250}])
    depois_r = next(l for l in leitor.get(f"/api/obras/evans/resumo?data={HOJE}").json()["linhas"] if l["rubrica"] == rubrica)
    depois_p = next(l for l in leitor.get(f"/api/obras/evans/painel?data={HOJE}").json()["linhas"] if l["rotulo"] == rubrica)
    assert math.isclose(depois_r["projetado_proximo"] - antes_r["projetado_proximo"], 1000)
    assert math.isclose(depois_r["projetado_mes"] - antes_r["projetado_mes"], 250)
    assert math.isclose(depois_p["P"] - antes_p["P"], -1250)          # Painel P = -Projetado Total
    grade = c.get(f"/api/obras/evans/projecao?data={HOJE}").json()
    projetos = next(s for s in grade["setores"] if s["codigo"] == "proj")
    assert projetos["editavel"] and not next(s for s in grade["setores"] if s["codigo"] == "mkt")["editavel"]


def test_novo_setor_cria_perfil(ambiente):
    adm = cliente(ambiente, "edu.adm")
    setor = adm.post("/api/obras/evans/setores", json={"codigo": "jur", "nome": "Jurídico"}).json()["id"]
    linha = adm.post("/api/obras/evans/linhas", json={"setor_id": setor, "nome": "Honorários",
                                          "rubrica": "Despesas de Incorporação"}).json()["id"]
    criado = adm.post("/api/usuarios", json={"email": "gil.jur@joy.test", "nome": "Gil", "perfil": "jur"})
    assert criado.status_code == 200
    gil = cliente(ambiente, criado.json()["id"])
    r = gil.put(f"/api/obras/evans/projecao?data={HOJE}", json=[{"linha_id": linha, "mes": "2027-01-31", "valor": 99}])
    assert r.status_code == 200
    assert adm.post("/api/obras/evans/setores", json={"codigo": "admin", "nome": "x"}).status_code == 422


def test_setor_nao_administra(ambiente):
    assert cliente(ambiente, "ana.mkt").post("/api/obras/evans/setores", json={"codigo": "x", "nome": "x"}).status_code == 403


# ------------------------------------------------------------------------ fontes
def test_aba_apis_restrita(ambiente):
    assert cliente(ambiente, "ana.mkt").get("/api/obras/evans/fontes").status_code == 403
    status = cliente(ambiente, "edu.adm").get("/api/obras/evans/fontes").json()
    assert {f["codigo"] for f in status["fontes"]} == {"custos_spe", "custos_nn", "saidas", "entradas",
                                                       "transferencias", "recebidas", "saldos"}
    assert all(f["ultima_ok"] and f["pendentes"] == 0 for f in status["fontes"])


def test_falha_do_graph_preserva_ultima_carga(ambiente):
    adm = cliente(ambiente, "edu.adm")
    antes = adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()["total"]
    relatorio = adm.post("/api/obras/evans/fontes/atualizar", json={"origem": "graph"}).json()
    assert all(r["status"] == "erro" and "Acesso negado" in r["mensagem"] for r in relatorio)
    assert adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()["total"] == antes
    fontes = adm.get("/api/obras/evans/fontes").json()["fontes"]
    assert all(f["ultima"]["status"] == "erro" and f["ultima_ok"] for f in fontes)


def test_pendencia_de_classificacao(ambiente):
    servico = ambiente["servico"]
    carga = servico.banco.um("SELECT id, dados FROM cargas WHERE obra = 'evans' AND fonte = 'saidas' AND status = 'ok' "
                             "ORDER BY id DESC LIMIT 1")
    valores = json.loads(carga["dados"])
    cab = valores[0]
    nova = [None] * len(cab)
    nova[cab.index("Empresa_es")], nova[cab.index("Num_es")] = 73, 999
    nova[cab.index("Data_es")], nova[cab.index("Valor_es")] = "2026-10-05", 321.0
    with servico.banco.transacao() as con:
        con.execute("UPDATE cargas SET dados = ? WHERE id = ?", (json.dumps(valores + [nova]), carga["id"]))

    adm = cliente(ambiente, "edu.adm")
    pendentes = adm.get("/api/obras/evans/fontes/saidas/pendentes").json()
    assert [p["concat"] for p in pendentes] == ["73 - 999"]
    antes = next(l for l in adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()["linhas"]
                 if l["rubrica"] == "Despesas Adm. da SPE")
    assert adm.post("/api/obras/evans/fontes/saidas/classificar",
                    json={"concat": "73 - 999", "classificacao": "Despesas Adm. da SPE"}).status_code == 200
    assert adm.get("/api/obras/evans/fontes/saidas/pendentes").json() == []
    depois = next(l for l in adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()["linhas"]
                  if l["rubrica"] == "Despesas Adm. da SPE")
    # Controle Saídas entram pelo mês da data: uma saída em 05/10 é "pago no mês" de outubro.
    assert math.isclose(depois["pago_mes"] - antes["pago_mes"], 321)
    assert math.isclose(depois["pago_ate"] - antes["pago_ate"], 0)


# ------------------------------------------------------------------------ saldos e premissas
def test_saldos_vem_da_fonte_e_alimentam_o_resumo(ambiente):
    """Saldo do mês anterior (Z5) = soma, por conta, do último saldo do mês na aba Saldo."""
    adm = cliente(ambiente, "edu.adm")
    resumo = adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()
    saldos = adm.get("/api/obras/evans/saldos").json()
    fim = [x for x in saldos if x["fim_de_mes"] and x["data"][:7] == resumo["datas"]["mes_analise"][:7]]
    assert fim and math.isclose(sum(x["saldo"] for x in fim), resumo["aporte_mes"]["saldo_anterior"])
    assert len({x["conta"] for x in fim}) == len(fim)                 # um saldo por conta
    servico = ambiente["servico"]
    carga = servico.banco.um("SELECT id, dados FROM cargas WHERE obra = 'evans' AND fonte = 'saldos' AND status = 'ok' ORDER BY id DESC LIMIT 1")
    valores = json.loads(carga["dados"])
    cab = valores[0]
    nova = [None] * len(cab)
    for coluna, valor in (("Empresa", 73), ("Data", resumo["datas"]["mes_analise"]), ("Conta", "99999-9"), ("Saldo", 1000)):
        nova[cab.index(coluna)] = valor
    with servico.banco.transacao() as con:
        con.execute("UPDATE cargas SET dados = ? WHERE id = ?", (json.dumps(valores + [nova]), carga["id"]))
    depois = adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()["aporte_mes"]["saldo_anterior"]
    assert math.isclose(depois - resumo["aporte_mes"]["saldo_anterior"], 1000)
    with servico.banco.transacao() as con:
        con.execute("UPDATE cargas SET dados = ? WHERE id = ?", (carga["dados"], carga["id"]))
    assert cliente(ambiente, "ana.mkt").get("/api/obras/evans/saldos").status_code == 403


def test_premissas(ambiente):
    dir_ = cliente(ambiente, "dora.dir")
    r = dir_.put("/api/obras/evans/parametros/premissas", json={"caixa_minimo": 150000})
    assert r.status_code == 200 and r.json()["caixa_minimo"] == 150000
    assert dir_.get(f"/api/obras/evans/resumo?data={HOJE}").json()["aporte_mes"]["caixa_minimo"] == 150000
    assert dir_.put("/api/obras/evans/parametros/premissas", json={"inexistente": 1}).status_code == 422
    assert cliente(ambiente, "ana.mkt").put("/api/obras/evans/parametros/premissas", json={}).status_code == 403
    dir_.put("/api/obras/evans/parametros/premissas", json={"caixa_minimo": 100000})


def test_historico_registra_acoes(ambiente):
    acoes = {h["acao"] for h in cliente(ambiente, "edu.adm").get("/api/obras/evans/historico").json()}
    assert {"projecao.salvar", "depara.classificar", "fonte.atualizar"} <= acoes


def test_custo_proximo_mes_automatico(ambiente):
    """Z22 deixa de ser digitado: é o projetado + contas a pagar do próximo mês (coluna S)."""
    resumo = cliente(ambiente, "dora.dir").get(f"/api/obras/evans/resumo?data={HOJE}").json()
    proximo = resumo["aporte_proximo"]
    assert proximo["custo_automatico"] is True
    assert math.isclose(proximo["custo_projetado"], resumo["total"]["projetado_proximo"])
    assert math.isclose(proximo["aporte_total"], max(0, proximo["custo_projetado"] + proximo["caixa_minimo"]
                                                     - proximo["saldo_anterior"] - proximo["receita_projetada"]))


def test_usuario_desativado_perde_acesso(ambiente):
    adm = cliente(ambiente, "edu.adm")
    novo = adm.post("/api/usuarios", json={"email": "temp@joy.test", "nome": "Temp", "perfil": "mkt"}).json()["id"]
    assert cliente(ambiente, novo).get("/api/eu").status_code == 200
    assert adm.patch(f"/api/usuarios/{novo}", json={"ativo": False}).status_code == 200
    assert cliente(ambiente, novo).get("/api/eu").status_code == 401
    assert adm.post("/api/usuarios", json={"email": "x", "nome": "X", "perfil": "mkt"}).status_code == 422


# ------------------------------------------------------------------------ login inativo
def test_sem_login_acesso_direto_com_perfil_fixo(ambiente):
    app = criar_app(servico=ambiente["servico"], login_ativo=False)
    c = TestClient(app)
    assert c.get("/api/config").json() == {"modo": "sem_login"}
    eu = c.get("/api/eu").json()
    assert eu["nome"] == "Acesso livre" and eu["perfil"] == "admin" and eu["login_ativo"] is False
    assert eu["permissoes"]["gerir_usuarios"] is False
    assert c.get(f"/api/obras/evans/resumo?data={HOJE}").status_code == 200
    assert c.get("/api/usuarios").status_code == 409          # gestão de usuários indisponível
    assert c.post("/api/usuarios", json={"email": "a@b.c", "nome": "A", "perfil": "mkt"}).status_code == 409


def test_respostas_da_api_nao_ficam_em_cache(ambiente):
    resposta = cliente(ambiente, "dora.dir").get(f"/api/obras/evans/resumo?data={HOJE}")
    assert resposta.headers["Cache-Control"] == "no-store"


def test_comparativo_projetado_incorrido(ambiente):
    c = cliente(ambiente, "ana.mkt")          # setor consulta qualquer setor (só leitura)
    d = c.get("/api/obras/evans/projecao/comparativo?mes=2026-09-30&setor=proj").json()
    rubricas = {p["rubrica"] for p in d["projetado"]}
    assert rubricas == {"Projetos"} and all(i["rubrica"] in rubricas for i in d["incorrido"])
    assert all(i["data"].startswith("2026-09") for i in d["incorrido"])
    assert math.isclose(d["totais"]["incorrido"], sum(i["valor"] for i in d["incorrido"]))
    assert math.isclose(d["totais"]["projetado"], sum(p["valor"] for p in d["projetado"]))
    assert math.isclose(d["totais"]["pago"] + d["totais"]["a_pagar"], d["totais"]["incorrido"])
    todos = c.get("/api/obras/evans/projecao/comparativo?mes=2026-09-30").json()
    assert len(todos["projetado"]) > len(d["projetado"])
    assert c.get("/api/obras/evans/projecao/comparativo?mes=2026-09-30&setor=xyz").status_code == 422


def test_dashboards_coerentes_com_resumo_e_projecao(ambiente):
    dir_ = cliente(ambiente, "dora.dir")
    d = dir_.get(f"/api/obras/evans/dashboards?data={HOJE}").json()
    resumo = dir_.get(f"/api/obras/evans/resumo?data={HOJE}").json()
    serie = d["exposicao"]["serie"]
    acumulado = 0
    for ponto in serie:                                    # acumulado = soma corrida do mensal
        acumulado += ponto["mensal"]
        assert math.isclose(ponto["acumulado"], acumulado, abs_tol=0.01)
    assert d["exposicao"]["pontos"]["B"]["valor"] == min(p["acumulado"] for p in serie)
    mes = d["recebimentos"][-1]
    assert mes["mes"] == resumo["datas"]["mes_atual"]
    # Recebidas do mês = receitas do Resumo; transferências da holding batem com a conta da SPE.
    assert math.isclose(mes["investidor"] + mes["receitas"], resumo["aporte_mes"]["receita_mes"])
    assert math.isclose(mes["holding"], resumo["conta"]["transferencias_holding"])
    comparativo = dir_.get(f"/api/obras/evans/projecao/comparativo?mes={resumo['datas']['mes_atual']}").json()
    no_mes = [v for valores in d["setores"]["valores"].values() for v in valores if v["mes"] == resumo["datas"]["mes_atual"]]
    assert math.isclose(sum(v["incorrido"] for v in no_mes), comparativo["totais"]["incorrido"])
    assert math.isclose(sum(v["projetado"] for v in no_mes), comparativo["totais"]["projetado"])
    assert cliente(ambiente, "ana.mkt").get(f"/api/obras/evans/dashboards?data={HOJE}").status_code == 403


def test_salvar_cronograma_do_aporte(ambiente):
    dir_ = cliente(ambiente, "dora.dir")
    url = "/api/obras/evans/parametros/cronograma"
    parcelas = [{"data": "2026-10-20", "percentual": 40}, {"data": "2026-10-05", "percentual": 60}]
    assert dir_.put(url, json={"mes": "2026-10-31", "parcelas": parcelas}).status_code == 200
    c = dir_.get(f"/api/obras/evans/resumo?data={HOJE}").json()["cronograma_aporte"]
    assert [p["data"] for p in c["parcelas"]] == ["2026-10-05", "2026-10-20"]          # ordenadas por data
    assert math.isclose(sum(p["valor"] for p in c["parcelas"]), c["total"])
    erros = [[{"data": "2026-10-05", "percentual": 60}],                                  # não soma 100%
             [{"data": "2026-11-05", "percentual": 100}],                                 # fora do mês
             [{"data": "2026-10-05", "percentual": 0}, {"data": "2026-10-06", "percentual": 100}]]
    for p in erros:
        assert dir_.put(url, json={"mes": "2026-10-31", "parcelas": p}).status_code == 422
    assert cliente(ambiente, "ana.mkt").put(url, json={"mes": "2026-10-31", "parcelas": parcelas}).status_code == 403
    assert dir_.put(url, json={"mes": "2026-10-31", "parcelas": []}).status_code == 200      # volta à parcela única
    assert not dir_.get(f"/api/obras/evans/resumo?data={HOJE}").json()["cronograma_aporte"]["programado"]


def test_abas_em_breve_exceto_para_admin(ambiente):
    assert cliente(ambiente, "dora.dir").get("/api/eu").json()["em_breve"] == ["dashboards", "painel"]
    assert cliente(ambiente, "edu.adm").get("/api/eu").json()["em_breve"] == []


# ------------------------------------------------------------------------ várias obras
@pytest.fixture(scope="module")
def com_berrini(ambiente):
    """Carrega a planilha da Berrini na mesma base de testes (uma vez)."""
    caminho = OBRAS_PADRAO[1].caminho_excel
    if not caminho or not caminho.exists():
        pytest.skip("planilha da Berrini ausente")
    return ambiente["servico"].obra("berrini").migrar_do_excel()


def test_lista_de_obras(ambiente):
    obras = cliente(ambiente, "ana.mkt").get("/api/obras").json()
    assert [o["codigo"] for o in obras][:2] == ["evans", "berrini"]
    assert set(obras[0]) == {"codigo", "nome", "modelo"}           # sem configuração para setor
    completas = cliente(ambiente, "edu.adm").get("/api/obras").json()
    assert completas[0]["empresa_spe"] == 73 and completas[1]["empresa_spe"] == 67


def test_obra_inexistente(ambiente):
    r = cliente(ambiente, "dora.dir").get(f"/api/obras/nao-existe/resumo?data={HOJE}")
    assert r.status_code == 404 and "não encontrada" in r.json()["detail"]


def test_dados_isolados_por_obra(ambiente, com_berrini):
    c = cliente(ambiente, "dora.dir")
    evans = c.get("/api/obras/evans/fontes").json()["fontes"]
    berrini = c.get("/api/obras/berrini/fontes").json()["fontes"]
    custos = lambda fontes: next(f for f in fontes if f["codigo"] == "custos_spe")
    assert custos(evans)["registros"] == 195 and custos(evans)["pendentes"] == 0
    # Na planilha da Berrini o DePara ainda está #N/A: tudo fica pendente, nada é "classificado como #N/A".
    assert custos(berrini)["registros"] == 0 and custos(berrini)["pendentes"] == 611
    # A aba Custos NN's da planilha da Berrini ainda é a cópia da Evans (78 linhas da obra J012N):
    # nenhuma entra na Berrini (código J011N) e a tela mostra o descarte.
    nn = next(f for f in berrini if f["codigo"] == "custos_nn")
    assert nn["registros"] == 0 and nn["outra_empresa"] == {"obra J012N": 78}
    assert c.get(f"/api/obras/berrini/resumo?data={HOJE}").json()["total"]["pago_ate"] == 0
    nn_evans = next(f for f in evans if f["codigo"] == "custos_nn")
    assert nn_evans["registros"] == 78 and nn_evans["outra_empresa"] == {}


def test_projecao_de_uma_obra_nao_afeta_a_outra(ambiente, com_berrini):
    c = cliente(ambiente, "dora.dir")
    linha_berrini = ambiente["servico"].banco.um(
        "SELECT l.id FROM linhas_projecao l JOIN setores s ON s.id = l.setor_id "
        "WHERE s.obra = 'berrini' AND l.nome = 'Marketing'")["id"]
    antes = c.get(f"/api/obras/evans/resumo?data={HOJE}").json()["total"]["projetado_proximo"]
    r = c.put(f"/api/obras/berrini/projecao?data={HOJE}",
              json=[{"linha_id": linha_berrini, "mes": "2026-11-30", "valor": 5000}])
    assert r.status_code == 200
    assert c.get(f"/api/obras/evans/resumo?data={HOJE}").json()["total"]["projetado_proximo"] == antes
    berrini = c.get(f"/api/obras/berrini/resumo?data={HOJE}").json()["total"]["projetado_proximo"]
    assert berrini >= 5000
    # A linha da Berrini não pode ser editada pela rota da Evans.
    r = c.put(f"/api/obras/evans/projecao?data={HOJE}",
              json=[{"linha_id": linha_berrini, "mes": "2026-11-30", "valor": 1}])
    assert r.status_code == 422


def test_cadastro_de_obra(ambiente):
    adm = cliente(ambiente, "edu.adm")
    r = adm.post("/api/obras", json={"codigo": "nova-obra", "nome": "Nova Obra", "empresa_spe": 99,
                                     "graph_item_id": "ITEM", "abas": {"recebidas": "Recebidos", "x": "y"}})
    assert r.status_code == 200 and r.json()["abas"] == {"recebidas": "Recebidos"}
    assert adm.get(f"/api/obras/nova-obra/resumo?data={HOJE}").status_code == 200
    setores = adm.get("/api/obras/nova-obra/setores").json()
    assert {s["codigo"] for s in setores} == {"mkt", "proj", "inc"}            # setores padrão criados
    assert adm.post("/api/obras", json={"codigo": "Inválido!", "nome": "X"}).status_code == 422
    assert cliente(ambiente, "dora.dir").post("/api/obras", json={"codigo": "z1", "nome": "Z"}).status_code == 403


def test_modelo_de_controle_custos(ambiente):
    adm = cliente(ambiente, "edu.adm")
    assert adm.post("/api/obras", json={"codigo": "x-modelo", "nome": "X", "modelo": "outro"}).status_code == 422
    r = adm.post("/api/obras", json={"codigo": "so-custos", "nome": "Só Custos", "modelo": "custos",
                                     "participacao_investidor": 0.85, "viabilidade": {"Terreno": 1_000_000}})
    assert r.status_code == 200 and r.json()["modelo"] == "custos"
    assert adm.get("/api/obras/so-custos/parametros").json()["premissas"]["participacao_investidor"] == 0
    resumo = adm.get(f"/api/obras/so-custos/resumo?data={HOJE}").json()
    assert resumo["modelo"] == "custos"
    assert resumo["custos"]["consumo"]["total"]["viabilidade"] == 1_000_000
    assert set(resumo["custos"]["gasto_mes"]) >= {"projetado", "lancado", "diferenca", "aderencia"}
    # O modelo "aporte" continua igual: sem o bloco de custos
    evans = adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()
    assert "custos" not in evans and "modelo" not in evans
    setor = {o["codigo"]: o["modelo"] for o in cliente(ambiente, "ana.mkt").get("/api/obras").json()}
    assert setor["so-custos"] == "custos" and setor["evans"] == "aporte"
    card = next(c for c in adm.get(f"/api/inicio?data={HOJE}").json() if c["codigo"] == "so-custos")
    assert card["modelo"] == "custos" and card["consumo"]["viabilidade"] == 1_000_000 and "alertas" in card
    # Editar sem mandar o modelo mantém o atual; o admin pode trocar
    assert adm.post("/api/obras", json={"codigo": "so-custos", "nome": "Só Custos 2"}).json()["modelo"] == "custos"
    assert adm.post("/api/obras", json={"codigo": "so-custos", "nome": "Só Custos",
                                        "modelo": "aporte"}).json()["modelo"] == "aporte"
    assert "custos" not in adm.get(f"/api/obras/so-custos/resumo?data={HOJE}").json()


def test_controle_custos_alertas_e_consumo():
    from backend.app.servicos import controle_custos
    linha = lambda rubrica, grupo, viab, pago_ate, pago_mes=0, a_pagar=0: {
        "rubrica": rubrica, "grupo": grupo, "viabilidade": viab, "pago_ate": pago_ate, "pago_mes": pago_mes,
        "a_pagar": a_pagar}
    resumo = {"linhas": [
        linha("Ok", "custo", 1000, 100), linha("Quase", "custo", 1000, 850, 60),
        linha("Estourou", "despesa", 100, 90, 30, a_pagar=5), linha("Sem viab", "despesa", 0, 10),
        linha("Zerada", "despesa", 0, 0), {"rubrica": "Total de Custos", "grupo": "subtotal", "viabilidade": 99},
        {"rubrica": "Retorno de Aporte Holding", "grupo": "aporte", "pago_ate": 500}]}
    c = controle_custos(resumo, {"projetado": 200, "incorrido": 250, "pago": 150, "a_pagar": 100})
    total = c["consumo"]["total"]
    assert total["viabilidade"] == 2100 and total["realizado"] == 1140 and total["saldo"] == 960
    assert total["a_pagar"] == 5 and c["consumo"]["custo"]["realizado"] == 1010
    assert [(a["rubrica"], a["nivel"]) for a in c["alertas"]] == [
        ("Sem viab", "sem_viabilidade"), ("Estourou", "estourou"), ("Quase", "atencao")]
    g = c["gasto_mes"]
    assert g["diferenca"] == 50 and g["aderencia"] == 1.25
    assert controle_custos(resumo, {})["gasto_mes"]["aderencia"] is None


def test_tela_inicial_um_card_por_obra(ambiente):
    setor = cliente(ambiente, "ana.mkt").get(f"/api/inicio?data={HOJE}").json()
    assert {c["codigo"] for c in setor} >= {"evans", "berrini"}
    assert all("aporte_total" not in c for c in setor)          # setor escolhe a obra, sem números do Resumo
    cards = cliente(ambiente, "dora.dir").get(f"/api/inicio?data={HOJE}").json()
    evans = next(c for c in cards if c["codigo"] == "evans")
    resumo = cliente(ambiente, "dora.dir").get(f"/api/obras/evans/resumo?data={HOJE}").json()
    assert math.isclose(evans["aporte_total"], resumo["aporte_mes"]["aporte_total"])
    assert evans["com_dados"] and evans["pendentes"] == 0 and "erro" not in evans


def test_cadastro_completo_com_viabilidade_e_linhas_copiadas(ambiente):
    adm = cliente(ambiente, "edu.adm")
    arquivos = adm.get("/api/sharepoint/arquivos").json()
    assert [a["nome"] for a in arquivos] == ["BD´s_JOY_EVANS.xlsx", "BD´s_JOY_NOVA.xlsx"]
    assert cliente(ambiente, "dora.dir").get("/api/sharepoint/arquivos").status_code == 403
    r = adm.post("/api/obras", json={"codigo": "brooklin", "nome": "Brooklin", "empresa_spe": 80,
                                     "graph_item_id": "ITEM-NOVO", "linhas_de": "evans",
                                     "viabilidade": {"Terreno": 1_000_000, "Projetos": 250_000}})
    assert r.status_code == 200
    viab = adm.get("/api/obras/brooklin/parametros").json()["viabilidade"]
    assert viab["Terreno"] == 1_000_000 and viab["Projetos"] == 250_000
    assert viab["Custo da Construção"] == 0                    # não herda a viabilidade da Evans
    nomes = lambda obra: sorted((s["codigo"], l["nome"]) for s in adm.get(f"/api/obras/{obra}/setores").json()
                                for l in s["linhas"])
    assert nomes("brooklin") == nomes("evans")                 # linhas copiadas da Evans
    assert any(c["codigo"] == "brooklin" for c in adm.get(f"/api/inicio?data={HOJE}").json())
    assert adm.post("/api/obras", json={"codigo": "x2", "nome": "X", "linhas_de": "nao-existe"}).status_code == 422


def test_viabilidade_editada_por_obra(ambiente):
    """Salvar a viabilidade de uma obra não mexe na das outras, e o Resumo usa a da própria obra."""
    adm = cliente(ambiente, "edu.adm")
    if adm.get("/api/obras/brooklin/parametros").status_code == 404:
        assert adm.post("/api/obras", json={"codigo": "brooklin", "nome": "Brooklin"}).status_code == 200
    evans_antes = adm.get("/api/obras/evans/parametros").json()["viabilidade"]
    params = adm.get("/api/obras/brooklin/parametros").json()
    assert set(params["grupos"]) == {"Despesas", "Custos"}
    r = adm.put("/api/obras/brooklin/parametros/viabilidade", json={"Terreno": 1_234_567.891})
    assert r.status_code == 200
    assert adm.get("/api/obras/brooklin/parametros").json()["viabilidade"]["Terreno"] == 1_234_567.891
    assert adm.get("/api/obras/evans/parametros").json()["viabilidade"] == evans_antes
    assert adm.put("/api/obras/brooklin/parametros/viabilidade", json={"Inexistente": 1}).status_code == 422


def test_rubricas_por_obra(ambiente):
    """Cada obra tem a sua lista de rubricas: criar, renomear e excluir mexe só nela, e o
    Resumo/Painel seguem a lista (rubrica nova entra no fim do grupo, sem deslocar as da planilha)."""
    adm = cliente(ambiente, "edu.adm")
    if adm.get("/api/obras/brooklin/parametros").status_code == 404:
        assert adm.post("/api/obras", json={"codigo": "brooklin", "nome": "Brooklin"}).status_code == 200
    grupos = adm.get("/api/obras/brooklin/parametros").json()["grupos"]
    evans_antes = adm.get("/api/obras/evans/parametros").json()
    lista = [{"nome": n, "grupo": g, "nome_anterior": n}
             for titulo, g in (("Despesas", "despesa"), ("Custos", "custo")) for n in grupos[titulo]]
    lista = [r for r in lista if r["nome"] != "Outorga"]                               # exclui
    for r in lista:
        if r["nome"] == "Projetos":
            r["nome"] = "Projetos e Aprovações"                                        # renomeia
    lista.append({"nome": "Paisagismo", "grupo": "custo"})                            # cria
    r = adm.put("/api/obras/brooklin/parametros/rubricas",
                json={"rubricas": lista, "viabilidade": {"Paisagismo": 50_000, "Projetos e Aprovações": 10}})
    assert r.status_code == 200, r.text
    params = adm.get("/api/obras/brooklin/parametros").json()
    assert "Outorga" not in params["viabilidade"] and "Projetos" not in params["viabilidade"]
    assert params["viabilidade"]["Paisagismo"] == 50_000
    assert params["grupos"]["Custos"][-1] == "Paisagismo"
    assert adm.get("/api/obras/evans/parametros").json() == evans_antes                # Evans intacta

    resumo = adm.get(f"/api/obras/brooklin/resumo?data={HOJE}").json()
    paisagismo = next(l for l in resumo["linhas"] if l["rubrica"] == "Paisagismo")
    assert paisagismo["grupo"] == "custo" and 39 < paisagismo["linha_excel"] < 40
    assert not any(l["rubrica"] == "Outorga" for l in resumo["linhas"])
    assert math.isclose(resumo["total"]["viabilidade"], sum(params["viabilidade"].values()))
    painel = adm.get(f"/api/obras/brooklin/painel?data={HOJE}").json()
    assert any(l["rotulo"] == "Paisagismo" and 56 < l["linha_excel"] < 59 for l in painel["linhas"])
    rubricas_projecao = [x["rubrica"] for x in adm.get(f"/api/obras/brooklin/projecao?data={HOJE}").json()["rubricas"]]
    assert "Paisagismo" in rubricas_projecao

    # Rubrica em uso por linha de projeção ativa não pode ser excluída
    setor = adm.get("/api/obras/brooklin/setores").json()[0]
    assert adm.post("/api/obras/brooklin/linhas", json={"setor_id": setor["id"], "nome": "PAISAGISMO | X",
                                                         "rubrica": "Paisagismo"}).status_code == 200
    sem = [r for r in lista if r["nome"] != "Paisagismo"]
    for r in sem:
        r["nome_anterior"] = r["nome"]
    r = adm.put("/api/obras/brooklin/parametros/rubricas", json={"rubricas": sem})
    assert r.status_code == 422 and "Paisagismo" in r.json()["detail"]
    repetida = sem + [{"nome": "Paisagismo", "grupo": "custo", "nome_anterior": "Paisagismo"},
                      {"nome": "paisagismo", "grupo": "custo"}]
    r = adm.put("/api/obras/brooklin/parametros/rubricas", json={"rubricas": repetida})
    assert r.status_code == 422 and "repetida" in r.json()["detail"]


def test_divisao_do_aporte_por_obra(ambiente):
    """Percentuais Joy+ × investidor por obra; obra sem investidor = aporte 100% Joy+."""
    adm = cliente(ambiente, "edu.adm")
    r = adm.post("/api/obras", json={"codigo": "solo-joy", "nome": "Solo Joy", "participacao_investidor": 0})
    assert r.status_code == 200, r.text
    premissas = adm.get("/api/obras/solo-joy/parametros").json()["premissas"]
    assert premissas["participacao_investidor"] == 0 and premissas["participacao_joy"] == 1
    resumo = adm.get(f"/api/obras/solo-joy/resumo?data={HOJE}").json()
    assert resumo["participacao"] == {"investidor": 0, "joy": 1, "com_investidor": False}
    assert resumo["aporte_mes"]["investidor"] == 0
    assert math.isclose(resumo["aporte_mes"]["joy"], resumo["aporte_mes"]["aporte_total"])
    assert adm.get(f"/api/obras/solo-joy/aportes?data={HOJE}").json()["participacao"]["com_investidor"] is False
    card = next(c for c in adm.get(f"/api/inicio?data={HOJE}").json() if c["codigo"] == "solo-joy")
    assert card["com_investidor"] is False

    # Evans: 85/15 por padrão; mudar uma obra não muda a outra; precisa somar 100%
    assert adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()["participacao"]["investidor"] == 0.85
    assert adm.put("/api/obras/solo-joy/parametros/premissas",
                   json={"participacao_investidor": 0.6, "participacao_joy": 0.3}).status_code == 422
    r = adm.put("/api/obras/solo-joy/parametros/premissas", json={"participacao_investidor": 0.7})
    assert r.status_code == 200 and math.isclose(r.json()["participacao_joy"], 0.3)
    assert adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()["participacao"]["investidor"] == 0.85
    assert adm.post("/api/obras", json={"codigo": "x-pct", "nome": "X", "participacao_investidor": 1.5}).status_code == 422


def test_linhas_de_outra_empresa_sao_descartadas():
    """Recebidas/Custos SPE/Saídas/Entradas/Saldos só aceitam a empresa da SPE da obra
    (ex.: consulta do Berrini trazendo recebimentos da Evans, empresa 73)."""
    from backend.app.fontes.normalizacao import normalizar
    cab = ["Empresa", "CódigoCliente", "Data_Recebimento", "Valor_Líquido"]
    linhas = [dict(zip(cab, v)) for v in ([67, 1, "2026-11-10", 100.0], [73, 2, "2026-11-10", 552500.0],
                                          [73, 2, "2026-11-12", 10500.0])]
    r = normalizar("recebidas", linhas, {}, empresa=67)
    assert [x.valor for x in r.registros] == [100.0] and r.outra_empresa == {73: 2}
    assert len(normalizar("recebidas", linhas, {}).registros) == 3       # sem obra: como a planilha
    # Custos NN's vêm da holding (empresa 10): filtra pelo código da obra na holding
    cab_nn = ["Empresa", "Obra", "NProcesso", "DocFiscal", "DataPagamento", "TotalLiquido", "Status", "Classificação"]
    nn = [dict(zip(cab_nn, [10, obra, 1, "NF1", "2026-11-10", 50.0, "Pago", "Projetos"])) for obra in ("J011N", "J012N")]
    r = normalizar("custos_nn", nn, {}, empresa=67, obra_holding="j011n")
    assert len(r.registros) == 1 and r.outra_empresa == {"obra J012N": 1}
    sem_codigo = normalizar("custos_nn", nn, {}, empresa=67)          # obra sem código: nenhuma linha NN entra
    assert sem_codigo.registros == [] and sem_codigo.outra_empresa == {"obra sem código na holding": 2}
    assert len(normalizar("custos_nn", nn, {}).registros) == 2           # sem obra: como a planilha
    # Transferências: só quando a SPE da obra é um dos lados
    cab_tb = ["Empresa_tb", "EmpresaCred_tb", "Data_tb", "Valor_tb"]
    tb = [dict(zip(cab_tb, v)) for v in ([10, 67, "2026-11-10", 1.0], [67, 1, "2026-11-10", 2.0],
                                         [10, 73, "2026-11-10", 4.0])]
    r = normalizar("transferencias", tb, {}, empresa=67)
    assert [x.valor for x in r.registros] == [1.0, 2.0] and r.outra_empresa == {"10 → 73": 1}


def test_carga_da_planilha_nao_copia_dados_de_outra_obra(ambiente, com_berrini):
    """A planilha da Berrini traz a Projeção_2, a viabilidade e o DePara da Evans: nada disso entra
    na Berrini (as obras não compartilham dados); os custos dela (SPE 67) entram normalmente."""
    ignorados = com_berrini["ignorados"]
    assert set(ignorados) == {"depara", "viabilidade", "projecao"}
    assert all("Evans" in motivo for motivo in ignorados.values())
    banco = ambiente["servico"].banco
    projecao_berrini = banco.um("SELECT count(*) AS n FROM projecoes p JOIN linhas_projecao l ON l.id = p.linha_id "
                                "JOIN setores s ON s.id = l.setor_id WHERE s.obra = 'berrini' "
                                "AND p.atualizado_por = 'migracao'")["n"]
    assert projecao_berrini == 0
    assert banco.um("SELECT count(*) AS n FROM depara WHERE obra = 'berrini'")["n"] == 0
    assert not any(ambiente["servico"].obra("berrini").viabilidade().values())
    # A Evans continua com os dados dela
    assert banco.um("SELECT count(*) AS n FROM depara WHERE obra = 'evans'")["n"] > 0
    assert any(ambiente["servico"].obra("evans").viabilidade().values())


def test_obras_existentes_recebem_o_codigo_da_holding(tmp_path):
    """Banco criado antes do campo: Evans e Berrini ganham o código da obra na holding ao iniciar."""
    banco = Banco(tmp_path / "antigo.sqlite3")
    Servico(banco, graph=GraphFalso(), admin=auth.AdminLocal()).inicializar()
    for codigo in ("evans", "berrini"):
        config = json.loads(banco.um("SELECT config FROM obras WHERE codigo = ?", codigo)["config"])
        config.pop("obra_holding")
        banco.executar("UPDATE obras SET config = ? WHERE codigo = ?", json.dumps(config), codigo)
    servico = Servico(banco, graph=GraphFalso(), admin=auth.AdminLocal())
    servico.inicializar()
    assert {o.codigo: o.obra_holding for o in servico.obras()} == {"evans": "J012N", "berrini": "J011N"}


def test_lancamentos_da_rubrica_somam_a_linha_do_resumo(ambiente):
    """Os lançamentos abertos sob cada rubrica de custo somam as colunas pagas e a pagar da linha."""
    adm = cliente(ambiente, "edu.adm")
    resumo = adm.get(f"/api/obras/evans/resumo?data={HOJE}").json()
    com_valor = 0
    for linha in resumo["linhas"]:
        if linha["grupo"] not in ("custo", "despesa"):
            continue
        itens = adm.get("/api/obras/evans/resumo/lancamentos", params={"rubrica": linha["rubrica"], "data": HOJE}).json()
        for coluna in ("pago_ate", "pago_mes", "a_pagar"):
            soma = sum(i["valor"] for i in itens if i["coluna"] == coluna)
            assert math.isclose(soma, linha[coluna], abs_tol=0.01), (linha["rubrica"], coluna, soma, linha[coluna])
        com_valor += bool(itens)
    assert com_valor > 0
    assert adm.get("/api/obras/evans/resumo/lancamentos", params={"rubrica": "Não existe"}).status_code == 422
