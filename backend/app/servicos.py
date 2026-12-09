"""Casos de uso do sistema.

`Servico` cuida do que é global (obras, usuários, papéis e permissões) e entrega um
`ServicoObra` para cada obra: parâmetros, fontes, DePara, cálculo, setores, projeção e
migração da planilha. Todo dado de obra é lido e gravado filtrado pela obra.
"""
from __future__ import annotations

import html
import json
import re
import time
import uuid
from collections import defaultdict
from dataclasses import fields, replace
from datetime import date

import requests

from . import auth, config
from .catalogo import (INICIO_LINHA_DO_TEMPO, MESES_LINHA_DO_TEMPO, PAPEIS_GERAIS, PAPEL_ADMIN, PERMISSOES,
                       PERMISSOES_PADRAO, PERMISSOES_SETOR, RUBRICAS, SETORES_PADRAO, VIABILIDADE_PADRAO,
                       GRUPOS_RUBRICA, MAX_RUBRICAS_NOVAS, Premissas, Rubrica, config_rubricas_padrao,
                       montar_rubricas)
from .db import Banco, agora, para_json
from .excel_funcoes import chave_texto, como_data, eomonth, meses_entre, texto_igual
from .fontes.definicoes import FONTES, FONTES_POR_CODIGO
from .fontes.graph import ClienteGraph, ErroGraph
from .fontes.montagem import montar_base
from .fontes.normalizacao import (chave_concat, classificacao_valida, listar_processos, montar_depara, normalizar,
                                  tabela_para_dicts)
from .fontes.relatorio_pdf import ErroRelatorio, ler_relatorio, para_tabela
from .motor import dashboards as painel_dashboards
from .motor.aportes import aportes_ate
from .motor.base import Base, LinhaProjecao
from .motor.painel import calcular_painel
from .motor.resumo import calcular_resumo, lancamentos_da_rubrica, saldo_fim_de_mes
from .obras import CODIGO_VALIDO, MODELO_PADRAO, MODELOS, OBRA_PADRAO, OBRAS_PADRAO, Obra

TIPO_PROJETADO = "Projetado"
TIPO_PROJETADO_TOTAL = "Projetado Total"
EMAIL_VALIDO = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
MAX_DESTINATARIOS = 30
# Fontes cujos lançamentos são "processos" a classificar nas rubricas da viabilidade.
FONTES_DE_PROCESSOS = ("custos_spe", "custos_nn")
MAX_PROCESSOS_POR_LOTE = 5000
MAX_CARGAS_GUARDADAS = 30


class ErroNegocio(Exception):
    """Erro de validação com mensagem para o usuário."""


class ErroConfirmacao(ErroNegocio):
    """Ação possível, mas que precisa de confirmação explícita (reenviar com forcar)."""


class ObraNaoEncontrada(ErroNegocio):
    pass


# ======================================================================== global
class Servico:
    def __init__(self, banco: Banco, graph: ClienteGraph | None = None,
                 admin: auth.AdminUsuarios | None = None, enviar_email=None):
        from . import microsoft
        self.banco = banco
        self.enviar_email = enviar_email or microsoft.enviar_email     # trocado nos testes
        self.graph = graph or ClienteGraph()
        self.admin = admin or (auth.AdminLocal() if auth.modo_local(banco) else auth.AdminSupabase())
        self._caches: dict[str, dict] = defaultdict(dict)     # cache de cálculo por obra

    # ---------------------------------------------------------------- inicialização
    def inicializar(self) -> None:
        """Carga inicial idempotente: obras padrão, dados iniciais de cada obra e permissões."""
        with self.banco.transacao() as con:
            existentes = {l["codigo"] for l in con.execute("SELECT codigo FROM obras").fetchall()}
            for obra in OBRAS_PADRAO:
                if obra.codigo not in existentes:
                    con.execute("INSERT INTO obras (codigo, nome, ordem, ativo, config) VALUES (?, ?, ?, 1, ?)",
                                (obra.codigo, obra.nome, obra.ordem, para_json(self._config_da_obra(obra))))
            # Obras que já existiam antes do campo "código da obra na holding" (Custos NN's): sem ele,
            # nenhuma linha NN entraria na obra. Só preenche quando está vazio.
            padrao = {o.codigo: o for o in OBRAS_PADRAO}
            for linha in con.execute("SELECT codigo, config FROM obras").fetchall():
                config_obra = json.loads(linha["config"] or "{}")
                if linha["codigo"] in padrao and not config_obra.get("obra_holding") \
                        and padrao[linha["codigo"]].obra_holding:
                    config_obra["obra_holding"] = padrao[linha["codigo"]].obra_holding
                    con.execute("UPDATE obras SET config = ? WHERE codigo = ?",
                                (para_json(config_obra), linha["codigo"]))
        for obra in self.obras(incluir_inativas=True):
            self.obra(obra.codigo).inicializar()
        self._semear_permissoes()

    @staticmethod
    def _config_da_obra(obra: Obra) -> dict:
        return {k: v for k, v in obra.como_dict().items() if k not in ("codigo", "nome", "ordem", "ativo")}

    def _semear_permissoes(self) -> None:
        """Garante as permissões do catálogo e um papel para admin, diretor e cada setor.

        Papel novo recebe as permissões padrão; papel existente não é alterado (o que foi
        ajustado na tela de permissões fica). Toda permissão é concedida ao admin, como o
        gatilho permissions_grant_admin faz no Supabase. Os papéis de setor são comuns às
        obras: o setor "mkt" de qualquer obra usa o papel "mkt".
        """
        with self.banco.transacao() as con:
            existentes = {l["key"] for l in con.execute("SELECT key FROM permissions").fetchall()}
            for chave, descricao in PERMISSOES.items():
                if chave in existentes:
                    continue
                con.execute("INSERT INTO permissions (id, key, description) VALUES (?, ?, ?)",
                            (str(uuid.uuid4()), chave, descricao))
                for papel, padrao in PERMISSOES_PADRAO.items():   # permissão nova: papéis que a têm no padrão
                    if chave in padrao:
                        con.execute("INSERT INTO role_permissions (role_id, permission_id) SELECT r.id, p.id "
                                    "FROM roles r CROSS JOIN permissions p WHERE r.key = ? AND p.key = ? "
                                    "ON CONFLICT DO NOTHING", (papel, chave))
            papeis = {k: (nome, desc, PERMISSOES_PADRAO[k]) for k, (nome, desc) in PAPEIS_GERAIS.items()}
            for setor in con.execute("SELECT codigo, nome FROM setores ORDER BY id").fetchall():
                papeis.setdefault(setor["codigo"], (setor["nome"], f"Setor {setor['nome']}", PERMISSOES_SETOR))
            for chave, (nome, descricao, padrao) in papeis.items():
                criar_papel(con, chave, nome, descricao, padrao)
            con.execute("INSERT INTO role_permissions (role_id, permission_id) SELECT r.id, p.id "
                        "FROM roles r CROSS JOIN permissions p WHERE r.key = ? ON CONFLICT DO NOTHING",
                        (PAPEL_ADMIN,))

    # ---------------------------------------------------------------- obras
    def obras(self, incluir_inativas: bool = False) -> list[Obra]:
        filtro = "" if incluir_inativas else "WHERE ativo = 1"
        return [Obra.de_dict({**json.loads(l["config"] or "{}"), "codigo": l["codigo"], "nome": l["nome"],
                              "ordem": l["ordem"], "ativo": bool(l["ativo"])})
                for l in self.banco.todos(f"SELECT * FROM obras {filtro} ORDER BY ordem, nome")]

    def obra(self, codigo: str) -> "ServicoObra":
        obra = next((o for o in self.obras(incluir_inativas=True) if o.codigo == codigo), None)
        if not obra:
            raise ObraNaoEncontrada(f"Obra '{codigo}' não encontrada.")
        return ServicoObra(self, obra, self._caches[codigo])

    def salvar_obra(self, dados: dict, autor: dict) -> Obra:
        """Cria ou altera uma obra. O código não muda depois de criado (ele identifica os dados)."""
        codigo = str(dados.get("codigo") or "").strip().lower()
        nome = str(dados.get("nome") or "").strip()
        if not CODIGO_VALIDO.match(codigo):
            raise ErroNegocio("Código da obra: letras minúsculas, números e hífen (2 a 31 caracteres).")
        if not nome:
            raise ErroNegocio("Informe o nome da obra.")
        inteiro = lambda chave: int(dados[chave]) if dados.get(chave) not in (None, "") else None
        texto = lambda chave: str(dados[chave]).strip() or None if dados.get(chave) is not None else None
        anterior = next((o for o in self.obras(incluir_inativas=True) if o.codigo == codigo), None)
        modelo = dados.get("modelo") or (anterior.modelo if anterior else MODELO_PADRAO)
        if modelo not in MODELOS:
            raise ErroNegocio("Modelo de controle inválido.")
        try:
            obra = Obra(codigo, nome, empresa_spe=inteiro("empresa_spe"), obra_holding=texto("obra_holding"),
                        cliente_investidor=inteiro("cliente_investidor"),
                        historico_aporte_investidor=texto("historico_aporte_investidor"),
                        graph_item_id=texto("graph_item_id"), arquivo_excel=texto("arquivo_excel"),
                        abas={k: str(v).strip() for k, v in (dados.get("abas") or {}).items()
                              if k in FONTES_POR_CODIGO and str(v or "").strip()},
                        ordem=int(dados.get("ordem") or 0), ativo=bool(dados.get("ativo", True)), modelo=modelo)
        except (TypeError, ValueError) as erro:
            raise ErroNegocio("Empresa, cliente e ordem precisam ser números inteiros.") from erro
        nova = not self.banco.um("SELECT 1 FROM obras WHERE codigo = ?", codigo)
        participacao = dados.get("participacao_investidor")
        if nova and modelo == "custos":
            participacao = 0                   # controle de custos: obra sem investidor
        if participacao is not None:
            try:
                participacao = float(participacao)
            except (TypeError, ValueError) as erro:
                raise ErroNegocio("Participação do investidor inválida.") from erro
            if not 0 <= participacao <= 1:
                raise ErroNegocio("A participação do investidor deve estar entre 0% e 100%.")
        viabilidade = dados.get("viabilidade") or {}
        rubricas_de = dados.get("rubricas_de") if nova else None
        if rubricas_de and not self.banco.um("SELECT 1 FROM obras WHERE codigo = ?", rubricas_de):
            raise ErroNegocio("Obra de origem das rubricas não encontrada.")
        nomes = self.obra(rubricas_de).nomes_rubricas() if rubricas_de else RUBRICAS
        if nova and set(viabilidade) - set(nomes):
            raise ErroNegocio("Viabilidade com rubrica desconhecida.")
        linhas_de = dados.get("linhas_de") or "padrao"
        if nova and linhas_de != "padrao" and not self.banco.um("SELECT 1 FROM obras WHERE codigo = ?", linhas_de):
            raise ErroNegocio("Obra de origem das linhas de projeção não encontrada.")
        with self.banco.transacao() as con:
            con.execute("INSERT INTO obras (codigo, nome, ordem, ativo, config) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT (codigo) DO UPDATE SET nome = excluded.nome, ordem = excluded.ordem, "
                        "ativo = excluded.ativo, config = excluded.config",
                        (codigo, nome, obra.ordem, int(obra.ativo), para_json(self._config_da_obra(obra))))
            self.banco.registrar(con, autor["login"], "obra.salvar", obra.como_dict())
        servico_obra = self.obra(codigo)
        if nova:
            # A obra nova nasce com a viabilidade informada (zero no que faltar), não com a da Evans,
            # e com as linhas de projeção do modelo padrão ou copiadas de outra obra.
            if rubricas_de:
                self.banco.salvar_parametro(codigo, "rubricas", self.obra(rubricas_de).config_rubricas())
            servico_obra.salvar_viabilidade({r: float(viabilidade.get(r) or 0) for r in nomes}, autor)
            if linhas_de != "padrao":
                servico_obra.copiar_linhas_de(self.obra(linhas_de))
        servico_obra.inicializar()
        if nova and participacao is not None:
            # Obra sem investidor: 0 (o aporte é 100% Joy+).
            servico_obra.salvar_premissas({"participacao_investidor": participacao}, autor)
        self._semear_permissoes()
        return obra

    def arquivos_sharepoint(self) -> list[dict]:
        """Planilhas da pasta de dados das obras, marcando as que já são de alguma obra."""
        usados = {o.graph_item_id: o.nome for o in self.obras(incluir_inativas=True) if o.graph_item_id}
        try:
            arquivos = self.graph.listar_pasta(config.GRAPH_PASTA_OBRAS)
        except (ErroGraph, requests.RequestException) as erro:
            raise ErroNegocio(str(erro)) from erro
        return [{**a, "obra": usados.get(a["id"])} for a in arquivos]

    def painel_inicio(self, hoje: date) -> list[dict]:
        """Um card por obra ativa: aporte do mês, custo do mês, saldo, pendências e atualização.
        Uma obra com problema não impede as demais de aparecer."""
        cards = []
        for obra in self.obras():
            card = {"codigo": obra.codigo, "nome": obra.nome, "empresa_spe": obra.empresa_spe,
                    "arquivo": bool(obra.graph_item_id), "modelo": obra.modelo}
            try:
                servico_obra = self.obra(obra.codigo)
                resumo = servico_obra.calcular("resumo", hoje)
                _, resultados = servico_obra.base()
                aporte = resumo["aporte_mes"]
                card.update({
                    "mes": resumo["datas"]["mes_atual"], "aporte_total": aporte.get("aporte_total"),
                    "investidor": aporte.get("investidor"), "joy": aporte.get("joy"),
                    "com_investidor": resumo["participacao"]["com_investidor"],
                    "custo_mes": aporte.get("custo_mes"), "saldo_anterior": aporte.get("saldo_anterior"),
                    "viabilidade": resumo["total"]["viabilidade"],
                    "pago_total": (resumo["total"].get("pago_ate") or 0) + (resumo["total"].get("pago_mes") or 0),
                    "pendentes": sum(len(r.pendentes) for r in resultados.values()),
                    "com_dados": any(r.linhas_lidas for r in resultados.values()),
                    "ultima_atualizacao": resumo["ultima_atualizacao"]})
                if obra.modelo == "custos":
                    custos = controle_custos(resumo, {})
                    card.update({"consumo": custos["consumo"]["total"], "alertas": len(custos["alertas"]),
                                 "gasto_mes": resumo["total"].get("total_mes")})
            except Exception as erro:          # noqa: BLE001 — o card mostra o erro, a tela segue
                card["erro"] = str(erro)[:200]
            cards.append(card)
        return cards

    # ---------------------------------------------------------------- papéis (comuns às obras)
    def perfis(self) -> dict[str, str]:
        """Papéis disponíveis (chave → nome), na ordem: admin, diretor e setores."""
        ordem = {k: i for i, k in enumerate(PAPEIS_GERAIS)}
        papeis = self.banco.todos("SELECT key, name FROM roles")
        papeis.sort(key=lambda p: (ordem.get(p["key"], len(ordem)), p["name"]))
        return {p["key"]: p["name"] for p in papeis}

    # ---------------------------------------------------------------- usuários
    def listar_usuarios(self) -> list[dict]:
        usuarios = self.banco.todos("SELECT CAST(id AS TEXT) AS usuario_id, email, full_name AS nome, "
                                    "active AS ativo, created_at AS criado_em FROM profiles ORDER BY full_name")
        papeis = defaultdict(list)
        for l in self.banco.todos("SELECT CAST(ur.user_id AS TEXT) AS usuario_id, r.key FROM user_roles ur "
                                  "JOIN roles r ON r.id = ur.role_id ORDER BY r.key"):
            papeis[l["usuario_id"]].append(l["key"])
        return [{**u, "ativo": bool(u["ativo"]), "criado_em": str(u["criado_em"]),
                 "papeis": papeis[u["usuario_id"]], "perfil": (papeis[u["usuario_id"]] or [None])[0]}
                for u in usuarios]

    def criar_usuario(self, email: str, nome: str, perfil: str, senha: str | None, autor: dict | None) -> str:
        """Cria o usuário no Supabase Auth (com senha ou convite por e-mail), o profile e o papel."""
        email = email.strip().lower()
        if "@" not in email or not nome.strip():
            raise ErroNegocio("Informe nome e e-mail válidos.")
        if perfil not in self.perfis():
            raise ErroNegocio("Perfil inválido.")
        if senha and len(senha) < 8:
            raise ErroNegocio("A senha precisa ter ao menos 8 caracteres.")
        try:
            usuario_id = self.admin.criar(email, nome, senha)
        except auth.ErroAutenticacao as erro:
            raise ErroNegocio(str(erro)) from erro
        auth.registrar_usuario(self.banco, usuario_id, email, nome, perfil, autor)
        return usuario_id

    def alterar_usuario(self, usuario_id: str, dados: dict, autor: dict) -> None:
        atual = self.banco.um("SELECT full_name, active FROM profiles WHERE id = ?", usuario_id)
        if not atual:
            raise ErroNegocio("Usuário não encontrado.")
        if dados.get("perfil") and dados["perfil"] not in self.perfis():
            raise ErroNegocio("Perfil inválido.")
        if dados.get("senha") and len(dados["senha"]) < 8:
            raise ErroNegocio("A senha precisa ter ao menos 8 caracteres.")
        ativo = bool(atual["active"]) if dados.get("ativo") is None else bool(dados["ativo"])
        try:
            self.admin.alterar(usuario_id, senha=dados.get("senha"),
                               bloqueado=None if dados.get("ativo") is None else not ativo)
        except auth.ErroAutenticacao as erro:
            raise ErroNegocio(str(erro)) from erro
        with self.banco.transacao() as con:
            con.execute("UPDATE profiles SET full_name = ?, active = ? WHERE id = ?",
                        (dados.get("nome") or atual["full_name"], ativo, usuario_id))
            if dados.get("perfil"):                    # a tela trabalha com um papel por usuário
                con.execute("DELETE FROM user_roles WHERE user_id = ?", (usuario_id,))
                con.execute("INSERT INTO user_roles (id, user_id, role_id, granted_by) "
                            "SELECT ?, ?, id, ? FROM roles WHERE key = ?",
                            (str(uuid.uuid4()), usuario_id, auth.uuid_ou_none(autor["id"]), dados["perfil"]))
            self.banco.registrar(con, autor["login"], "usuario.alterar",
                                 {"usuario_id": usuario_id, "perfil": dados.get("perfil"), "ativo": ativo,
                                  "senha_redefinida": bool(dados.get("senha"))})

    # ---------------------------------------------------------------- papéis e permissões
    def matriz_permissoes(self) -> dict:
        concessoes = defaultdict(list)
        for l in self.banco.todos("SELECT r.key AS papel, p.key AS permissao FROM role_permissions rp "
                                  "JOIN roles r ON r.id = rp.role_id JOIN permissions p ON p.id = rp.permission_id"):
            concessoes[l["papel"]].append(l["permissao"])
        papeis = {p["key"]: p for p in self.banco.todos("SELECT key, name, description FROM roles")}
        ordem = list(PERMISSOES)
        permissoes = self.banco.todos("SELECT key, description FROM permissions")
        permissoes.sort(key=lambda p: ordem.index(p["key"]) if p["key"] in ordem else len(ordem))
        permissoes = [p for p in permissoes if p["key"] in PERMISSOES]   # só as que o app usa
        return {"permissoes": permissoes, "papel_admin": PAPEL_ADMIN,
                "papeis": [{**papeis[k], "permissoes": sorted(concessoes[k])} for k in self.perfis()]}

    def alterar_permissao(self, papel: str, permissao: str, concedida: bool, autor: dict) -> None:
        if papel == PAPEL_ADMIN:
            raise ErroNegocio("O papel admin tem sempre todas as permissões.")
        ids = self.banco.um("SELECT r.id AS papel_id, p.id AS permissao_id FROM roles r, permissions p "
                            "WHERE r.key = ? AND p.key = ?", papel, permissao)
        if not ids:
            raise ErroNegocio("Papel ou permissão inválidos.")
        with self.banco.transacao() as con:
            if concedida:
                con.execute("INSERT INTO role_permissions (role_id, permission_id) VALUES (?, ?) "
                            "ON CONFLICT DO NOTHING", (ids["papel_id"], ids["permissao_id"]))
            else:
                con.execute("DELETE FROM role_permissions WHERE role_id = ? AND permission_id = ?",
                            (ids["papel_id"], ids["permissao_id"]))
            self.banco.registrar(con, autor["login"], "permissao.alterar",
                                 {"papel": papel, "permissao": permissao, "concedida": concedida})

    def historico(self, obra: str | None, limite: int) -> list[dict]:
        """Ações da obra e as globais (usuários, permissões, obras)."""
        return self.banco.todos("SELECT * FROM historico WHERE obra = ? OR obra IS NULL ORDER BY id DESC LIMIT ?",
                                obra, min(limite, 1000))


# Modelo "custos": rubrica em alerta a partir de 90% da viabilidade consumida; acima de 100% estourou.
ALERTA_ATENCAO = 0.9


def controle_custos(resumo: dict, gasto_mes: dict) -> dict:
    """Cards do modelo de controle de custos, a partir das linhas do Resumo.

    Realizado = pago até o mês anterior + pago no mês (a mesma conta do "% Consumido" da
    tabela). Saldo a gastar = viabilidade − realizado. O gasto do mês compara o projetado
    pelos setores no mês com o lançado (pago + a pagar), como em Projeção › Comparativo.
    """
    def consumo(linhas: list[dict]) -> dict:
        viabilidade = sum(l.get("viabilidade") or 0 for l in linhas)
        realizado = sum((l.get("pago_ate") or 0) + (l.get("pago_mes") or 0) for l in linhas)
        return {"viabilidade": viabilidade, "realizado": realizado,
                "a_pagar": sum(l.get("a_pagar") or 0 for l in linhas),
                "saldo": viabilidade - realizado, "pct": realizado / viabilidade if viabilidade else None}

    rubricas = [l for l in resumo["linhas"] if l["grupo"] in ("despesa", "custo")]
    alertas = []
    for l in rubricas:
        c = consumo([l])
        if c["viabilidade"] <= 0:
            if c["realizado"] > 0.005:          # gasto numa rubrica sem viabilidade
                alertas.append({"rubrica": l["rubrica"], "grupo": l["grupo"], **c, "nivel": "sem_viabilidade"})
        elif c["pct"] >= ALERTA_ATENCAO:
            alertas.append({"rubrica": l["rubrica"], "grupo": l["grupo"], **c,
                            "nivel": "estourou" if c["pct"] > 1 else "atencao"})
    alertas.sort(key=lambda a: (a["nivel"] != "sem_viabilidade", -(a["pct"] or 0)))
    projetado, lancado = gasto_mes.get("projetado") or 0, gasto_mes.get("incorrido") or 0
    return {
        "consumo": {"total": consumo(rubricas), "custo": consumo([l for l in rubricas if l["grupo"] == "custo"]),
                    "despesa": consumo([l for l in rubricas if l["grupo"] == "despesa"])},
        "alertas": alertas, "limite_atencao": ALERTA_ATENCAO,
        "gasto_mes": {"projetado": projetado, "lancado": lancado, "pago": gasto_mes.get("pago") or 0,
                      "a_pagar": gasto_mes.get("a_pagar") or 0, "diferenca": lancado - projetado,
                      "aderencia": lancado / projetado if projetado else None},
    }


def criar_papel(con, chave: str, nome: str, descricao: str, permissoes: list[str]) -> None:
    if con.execute("SELECT 1 FROM roles WHERE key = ?", (chave,)).fetchone():
        return
    papel_id = str(uuid.uuid4())
    con.execute("INSERT INTO roles (id, key, name, description) VALUES (?, ?, ?, ?)",
                (papel_id, chave, nome, descricao))
    for permissao in permissoes:
        con.execute("INSERT INTO role_permissions (role_id, permission_id) SELECT ?, id FROM permissions "
                    "WHERE key = ? ON CONFLICT DO NOTHING", (papel_id, permissao))


# ======================================================================== por obra
class ServicoObra:
    def __init__(self, servico: Servico, obra: Obra, cache: dict):
        self.servico = servico
        self.banco = servico.banco
        self.graph = servico.graph
        self.obra = obra
        self.codigo = obra.codigo
        self._cache = cache
        self._versao_obra = para_json(obra.como_dict())     # config entra na chave do cache

    def inicializar(self) -> None:
        """Setores/linhas padrão, premissas e viabilidade da obra, se ainda não existirem."""
        with self.banco.transacao() as con:
            if not con.execute("SELECT 1 FROM setores WHERE obra = ? LIMIT 1", (self.codigo,)).fetchone():
                for ordem, setor in enumerate(SETORES_PADRAO):
                    sid = con.execute("INSERT INTO setores (obra, codigo, nome, ordem) VALUES (?, ?, ?, ?) "
                                      "RETURNING id", (self.codigo, setor["codigo"], setor["nome"], ordem)
                                      ).fetchone()["id"]
                    for i, (nome, rubrica) in enumerate(setor["linhas"]):
                        con.execute("INSERT INTO linhas_projecao (setor_id, nome, rubrica, ordem) "
                                    "VALUES (?, ?, ?, ?)", (sid, nome, rubrica, i))
        if self.banco.parametro(self.codigo, "premissas") is None:
            self.banco.salvar_parametro(self.codigo, "premissas", Premissas().como_dict())
        if self.banco.parametro(self.codigo, "viabilidade") is None:
            self.banco.salvar_parametro(self.codigo, "viabilidade", self._viabilidade_inicial())

    def copiar_linhas_de(self, origem: "ServicoObra") -> None:
        """Setores e linhas de projeção (sem valores) iguais aos de outra obra; só se esta ainda não tem setores."""
        with self.banco.transacao() as con:
            if con.execute("SELECT 1 FROM setores WHERE obra = ? LIMIT 1", (self.codigo,)).fetchone():
                return
            for setor in origem.setores():
                sid = con.execute("INSERT INTO setores (obra, codigo, nome, ordem) VALUES (?, ?, ?, ?) RETURNING id",
                                  (self.codigo, setor["codigo"], setor["nome"], setor["ordem"])).fetchone()["id"]
                for linha in setor["linhas"]:
                    con.execute("INSERT INTO linhas_projecao (setor_id, nome, rubrica, ordem) VALUES (?, ?, ?, ?)",
                                (sid, linha["nome"], linha["rubrica"], linha["ordem"]))
            self._registrar(con, None, "setores.copiar", {"de": origem.codigo})

    def _registrar(self, con, usuario: dict | None, acao: str, detalhe=None) -> None:
        self.banco.registrar(con, usuario and usuario["login"], acao, detalhe, obra=self.codigo)

    # ---------------------------------------------------------------- parâmetros
    def premissas(self) -> Premissas:
        dados = self.banco.parametro(self.codigo, "premissas", {})
        validos = {f.name for f in fields(Premissas)}
        return Premissas(**{k: v for k, v in dados.items() if k in validos})

    def _viabilidade_inicial(self) -> dict[str, float]:
        """Valores da planilha só para a obra de origem (Evans); as demais começam zeradas."""
        if self.codigo == OBRA_PADRAO:
            return dict(VIABILIDADE_PADRAO)
        return {rubrica: 0.0 for rubrica in RUBRICAS}

    def viabilidade(self) -> dict[str, float]:
        """Viabilidade (EVE) por rubrica da obra, na ordem do relatório; sem valor salvo = valor inicial."""
        salva = self.banco.parametro(self.codigo, "viabilidade", {})
        inicial = self._viabilidade_inicial()
        return {nome: float(salva.get(nome, inicial.get(nome, 0.0))) for nome in self.nomes_rubricas()}

    # ---------------------------------------------------------------- rubricas da obra
    def config_rubricas(self) -> list[dict]:
        return self.banco.parametro(self.codigo, "rubricas") or config_rubricas_padrao()

    def rubricas(self) -> list[Rubrica]:
        return montar_rubricas(self.config_rubricas())

    def nomes_rubricas(self) -> list[str]:
        return [r.nome for r in self.rubricas()]

    def grupos_rubricas(self) -> dict[str, list[str]]:
        rubricas = self.rubricas()
        return {"Despesas": [r.nome for r in rubricas if r.grupo == "despesa"],
                "Custos": [r.nome for r in rubricas if r.grupo == "custo"]}

    def salvar_rubricas(self, lista: list[dict], viabilidade: dict | None, usuario: dict,
                        forcar: bool = False) -> dict:
        """Rubricas da obra, na ordem: [{nome, grupo, nome_anterior?}] e, junto, a viabilidade.

        Renomear leva junto a viabilidade, as linhas de projeção e as classificações do DePara
        desta obra. Excluir é recusado se houver linha de projeção ativa na rubrica; com
        lançamentos classificados nela, só com `forcar` (eles deixam de aparecer no relatório)."""
        atuais = {r.nome: r for r in self.rubricas()}
        nova_config, vistos, renomes, origem_de = [], set(), {}, {}
        for item in lista:
            nome = " ".join(str(item.get("nome") or "").split())
            grupo = item.get("grupo")
            if not nome or grupo not in GRUPOS_RUBRICA:
                raise ErroNegocio("Cada rubrica precisa de nome e grupo (despesa ou custo).")
            if chave_texto(nome) in vistos:
                raise ErroNegocio(f'Rubrica repetida: "{nome}".')
            vistos.add(chave_texto(nome))
            anterior = item.get("nome_anterior")
            origem = atuais.get(anterior) if anterior else None
            if anterior and not origem:
                raise ErroNegocio(f'Rubrica "{anterior}" não existe nesta obra.')
            if origem:
                origem_de[nome] = anterior
                if anterior != nome:
                    renomes[anterior] = nome
            padrao = origem.padrao if origem and origem.grupo == grupo else None
            nova_config.append({"nome": nome, "grupo": grupo, "padrao": padrao})
        for grupo in GRUPOS_RUBRICA:
            if sum(1 for c in nova_config if c["grupo"] == grupo and not c["padrao"]) > MAX_RUBRICAS_NOVAS:
                raise ErroNegocio(f"Limite de {MAX_RUBRICAS_NOVAS} rubricas novas por grupo.")
        removidas = [n for n in atuais if n not in origem_de.values()]
        if removidas:
            em_uso = {l["rubrica"] for l in self.banco.todos(
                "SELECT DISTINCT l.rubrica FROM linhas_projecao l JOIN setores s ON s.id = l.setor_id "
                "WHERE s.obra = ? AND l.ativo = 1", self.codigo)}
            usadas = sorted(em_uso & set(removidas))
            if usadas:
                raise ErroNegocio("Há linhas de projeção ativas em: " + ", ".join(usadas)
                                  + ". Mude a rubrica dessas linhas (aba Projeção) antes de excluir.")
            classificadas = sorted({d["classificacao"] for d in self.banco.todos(
                "SELECT DISTINCT classificacao FROM depara WHERE obra = ?", self.codigo)} & set(removidas))
            if classificadas and not forcar:
                raise ErroConfirmacao("Há lançamentos classificados (DePara) em: " + ", ".join(classificadas)
                                      + ". Ao excluir, eles deixam de aparecer no relatório desta obra.")
        viab_atual = self.viabilidade()
        nova_viab = {c["nome"]: viab_atual.get(origem_de.get(c["nome"], ""), 0.0) for c in nova_config}
        for nome, valor in (viabilidade or {}).items():
            if nome not in nova_viab:
                raise ErroNegocio(f"Rubricas desconhecidas: {nome}")
            nova_viab[nome] = float(valor)
        with self.banco.transacao() as con:
            for chave, valor in (("rubricas", nova_config), ("viabilidade", nova_viab)):
                con.execute("INSERT INTO parametros (obra, chave, valor) VALUES (?, ?, ?) "
                            "ON CONFLICT (obra, chave) DO UPDATE SET valor = excluded.valor",
                            (self.codigo, chave, para_json(valor)))
            for antigo, novo in renomes.items():
                con.execute("UPDATE linhas_projecao SET rubrica = ? WHERE rubrica = ? AND setor_id IN "
                            "(SELECT id FROM setores WHERE obra = ?)", (novo, antigo, self.codigo))
                con.execute("UPDATE depara SET classificacao = ? WHERE classificacao = ? AND obra = ?",
                            (novo, antigo, self.codigo))
            self._registrar(con, usuario, "rubricas.salvar",
                            {"rubricas": nova_config, "renomeadas": renomes, "removidas": removidas})
        return {"rubricas": nova_config, "viabilidade": self.viabilidade()}

    def salvar_premissas(self, dados: dict, usuario: dict) -> Premissas:
        atual = self.premissas().como_dict()
        for chave, valor in dados.items():
            if chave not in atual:
                raise ErroNegocio(f"Premissa desconhecida: {chave}")
            if chave == "cronogramas_aporte":
                raise ErroNegocio("O cronograma do aporte é salvo em /parametros/cronograma.")
            if chave == "custo_projetado_proximo" and valor is None:
                pass                                    # volta ao cálculo automático
            else:
                valor = float(valor)
            atual[chave] = valor
        if "participacao_investidor" in dados or "participacao_joy" in dados:
            pi = atual["participacao_investidor"]
            if "participacao_joy" not in dados:          # informou só o investidor: Joy+ completa 100%
                atual["participacao_joy"] = round(1 - pi, 10)
            pj = atual["participacao_joy"]
            if not (0 <= pi <= 1 and 0 <= pj <= 1) or abs(pi + pj - 1) > 1e-9:
                raise ErroNegocio("A divisão do aporte precisa somar 100% (investidor + Joy+).")
        self.banco.salvar_parametro(self.codigo, "premissas", atual)
        with self.banco.transacao() as con:
            self._registrar(con, usuario, "premissas.salvar", dados)
        return self.premissas()

    def salvar_cronograma(self, mes, parcelas: list[dict], usuario: dict) -> Premissas:
        """Cronograma do aporte de um mês: 1 a 12 parcelas com data no mês e percentuais que
        somam 100%. Sem parcelas, volta à parcela única no dia 1."""
        mes = como_data(mes)
        if not mes:
            raise ErroNegocio("Mês inválido.")
        mes = eomonth(mes)
        normalizadas = []
        for p in parcelas:
            data = como_data(p.get("data"))
            percentual = float(p.get("percentual") or 0)
            if not data or eomonth(data) != mes:
                raise ErroNegocio(f"Cada parcela precisa ter data dentro de {mes.strftime('%m/%Y')}.")
            if percentual <= 0:
                raise ErroNegocio("O percentual de cada parcela precisa ser maior que zero.")
            normalizadas.append({"data": data.isoformat(), "percentual": round(percentual, 6)})
        if len(normalizadas) > 12:
            raise ErroNegocio("No máximo 12 parcelas por mês.")
        if normalizadas and abs(sum(p["percentual"] for p in normalizadas) - 100) > 0.01:
            raise ErroNegocio("As parcelas precisam somar 100% do aporte do mês.")
        normalizadas.sort(key=lambda p: p["data"])
        atual = self.premissas().como_dict()
        cronogramas = dict(atual.get("cronogramas_aporte") or {})
        chave = mes.strftime("%Y-%m")
        if normalizadas:
            cronogramas[chave] = normalizadas
        else:
            cronogramas.pop(chave, None)
        atual["cronogramas_aporte"] = cronogramas
        self.banco.salvar_parametro(self.codigo, "premissas", atual)
        with self.banco.transacao() as con:
            self._registrar(con, usuario, "cronograma.salvar", {"mes": chave, "parcelas": normalizadas})
        return self.premissas()

    # ---------------------------------------------------------------- envio do Resumo por e-mail
    def destinatarios(self) -> list[dict]:
        """E-mails já usados nesta obra, para marcar de novo nos próximos envios."""
        return self.banco.todos("SELECT id, email, ultimo_envio FROM destinatarios_email WHERE obra = ? "
                                "ORDER BY ultimo_envio IS NULL, ultimo_envio DESC, email", self.codigo)

    def remover_destinatario(self, destinatario_id: int, usuario: dict) -> None:
        linha = self.banco.um("SELECT email FROM destinatarios_email WHERE id = ? AND obra = ?",
                              destinatario_id, self.codigo)
        if not linha:
            raise ErroNegocio("Destinatário não encontrado.")
        self.banco.executar("DELETE FROM destinatarios_email WHERE id = ?", destinatario_id)
        self.banco.registrar(None, usuario["login"], "email.destinatario_remover", {"email": linha["email"]},
                             obra=self.codigo)

    def enviar_resumo(self, usuario: dict, para: list[str], assunto: str, mensagem: str,
                      pdf: bytes, nome_arquivo: str) -> dict:
        """Envia o PDF do Resumo pela conta Microsoft do usuário e guarda os destinatários da obra."""
        from . import microsoft
        if not microsoft.modo_entra():
            raise ErroNegocio("O envio por e-mail precisa do login Microsoft 365 (AUTH_MODE=entra).")
        emails = list(dict.fromkeys(e.strip().lower() for e in para if e and e.strip()))
        invalidos = [e for e in emails if not EMAIL_VALIDO.match(e)]
        if invalidos:
            raise ErroNegocio(f"E-mail inválido: {', '.join(invalidos)}")
        if not emails:
            raise ErroNegocio("Informe ao menos um destinatário.")
        if len(emails) > MAX_DESTINATARIOS:
            raise ErroNegocio(f"No máximo {MAX_DESTINATARIOS} destinatários por envio.")
        if not pdf.startswith(b"%PDF"):
            raise ErroNegocio("O anexo não é um PDF.")
        assunto = " ".join(assunto.split())[:200] or f"{'Controle de Custos e Despesas' if self.obra.modelo == 'custos' else 'Relatório de Aporte'} · {self.obra.nome}"
        nome_arquivo = re.sub(r'[\\/:*?"<>|]+', "-", nome_arquivo.strip())[:120] or "Relatorio de Aporte.pdf"
        if not nome_arquivo.lower().endswith(".pdf"):
            nome_arquivo += ".pdf"
        paragrafos = "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>"
                             for p in mensagem.strip().split("\n\n") if p.strip())
        try:
            self.servico.enviar_email(self.banco, usuario["usuario_id"], emails, assunto,
                                      f'<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px">{paragrafos}</div>',
                                      nome_arquivo, pdf)
        except microsoft.ErroMicrosoft as erro:
            raise ErroNegocio(str(erro)) from erro
        quando = agora()
        for email in emails:
            self.banco.executar("INSERT INTO destinatarios_email (obra, email, criado_por, criado_em, ultimo_envio) "
                                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (obra, email) DO UPDATE SET "
                                "ultimo_envio = excluded.ultimo_envio", self.codigo, email, usuario["login"],
                                quando, quando)
        self.banco.registrar(None, usuario["login"], "email.enviar_resumo",
                             {"para": emails, "assunto": assunto, "arquivo": nome_arquivo}, obra=self.codigo)
        return {"enviado_para": emails}

    def salvar_viabilidade(self, dados: dict[str, float], usuario: dict | None) -> dict:
        desconhecidas = set(dados) - set(self.nomes_rubricas())
        if desconhecidas:
            raise ErroNegocio(f"Rubricas desconhecidas: {', '.join(sorted(desconhecidas))}")
        atual = {**self.viabilidade(), **{k: float(v) for k, v in dados.items()}}
        self.banco.salvar_parametro(self.codigo, "viabilidade", atual)
        with self.banco.transacao() as con:
            self._registrar(con, usuario, "viabilidade.salvar", dados)
        return atual

    # ---------------------------------------------------------------- base e cálculo
    def _ultima_carga_ok(self, fonte: str) -> dict | None:
        return self.banco.um("SELECT * FROM cargas WHERE obra = ? AND fonte = ? AND status = 'ok' "
                             "ORDER BY id DESC LIMIT 1", self.codigo, fonte)

    def depara(self) -> dict[str, list[tuple]]:
        pares = defaultdict(list)
        for linha in self.banco.todos("SELECT fonte, concat, classificacao FROM depara WHERE obra = ?", self.codigo):
            pares[linha["fonte"]].append((linha["concat"], linha["classificacao"]))
        return pares

    def projecao_para_motor(self) -> list[LinhaProjecao]:
        """Gera a Projeção_2: uma linha por linha/mês e o total por rubrica/mês."""
        linhas, totais = [], defaultdict(float)
        for p in self.banco.todos(
                "SELECT l.nome, l.rubrica, p.mes, p.valor FROM projecoes p "
                "JOIN linhas_projecao l ON l.id = p.linha_id JOIN setores s ON s.id = l.setor_id "
                "WHERE s.obra = ? AND p.valor <> 0 AND l.ativo = 1 AND s.ativo = 1", self.codigo):
            mes = date.fromisoformat(p["mes"])
            linhas.append(LinhaProjecao(p["nome"], mes, TIPO_PROJETADO, p["valor"]))
            totais[(p["rubrica"], mes)] += p["valor"]
        linhas += [LinhaProjecao(r, m, TIPO_PROJETADO_TOTAL, v) for (r, m), v in totais.items()]
        return linhas

    def base(self) -> tuple[Base, dict]:
        chave = ("base", self.banco.versao, self._versao_obra)
        if chave not in self._cache:
            tabelas, ultima = {}, None
            for fonte in FONTES:
                carga = self._ultima_carga_ok(fonte.codigo)
                tabelas[fonte.codigo] = json.loads(carga["dados"]) if carga else []
                if carga and (ultima is None or carga["iniciado_em"] > ultima):
                    ultima = carga["iniciado_em"]
            self._cache.clear()
            base, resultados = montar_base(tabelas, self.depara(), self.projecao_para_motor(), ultima, self.obra)
            base.rubricas = self.rubricas()                  # rubricas da obra (Resumo e Painel)
            self._cache[chave] = (base, resultados)
        return self._cache[chave]

    def calcular(self, aba: str, hoje: date) -> dict:
        base, _ = self.base()                       # garante o cache da versão atual
        chave = (aba, hoje, self.banco.versao, self._versao_obra)
        if chave not in self._cache:
            funcao = calcular_resumo if aba == "resumo" else calcular_painel
            self._cache[chave] = funcao(base, hoje, self.viabilidade(), self.premissas())
        return self._cache[chave]

    # ---------------------------------------------------------------- fontes (APIs)
    def atualizar_fontes(self, origem: str, usuario: dict | None, codigos=None,
                         tabelas_excel: dict | None = None) -> list[dict]:
        """Busca as fontes, valida e grava uma carga por fonte (a última 'ok' é a usada)."""
        if origem not in ("graph", "excel"):
            raise ErroNegocio("Origem inválida.")
        codigos = codigos or [f.codigo for f in FONTES]
        if origem == "excel" and tabelas_excel is None:
            caminho = self.obra.caminho_excel
            if not caminho or not caminho.exists():
                raise ErroNegocio("A planilha desta obra não está disponível neste servidor. Use o SharePoint.")
            from .fontes.excel import ler_planilha
            tabelas_excel = ler_planilha(caminho).tabelas
        depara = {k: montar_depara(v) for k, v in self.depara().items()}
        relatorio = []
        for codigo in codigos:
            fonte = FONTES_POR_CODIGO[codigo]
            inicio = time.perf_counter()
            status, mensagem, valores = "ok", None, []
            try:
                valores = (tabelas_excel[codigo] if origem == "excel"
                           else self.graph.ler_aba(self.obra.graph_item_id, self.obra.aba(fonte)))
                avaliacao = normalizar(codigo, tabela_para_dicts(valores), depara.get(codigo, {}),
                                       self.obra.empresa_spe, self.obra.obra_holding)
                if not valores:
                    status, mensagem = "erro", "A aba voltou vazia."
                elif avaliacao.colunas_ausentes:
                    status, mensagem = "erro", "Colunas ausentes: " + ", ".join(avaliacao.colunas_ausentes)
            except ErroGraph as erro:
                status, mensagem = "erro", str(erro)
            except requests.RequestException as erro:
                status, mensagem = "erro", f"Falha de comunicação: {erro}"
            duracao = round(time.perf_counter() - inicio, 2)
            with self.banco.transacao() as con:
                con.execute("INSERT INTO cargas (obra, fonte, origem, iniciado_em, duracao_s, status, linhas, "
                            "mensagem, dados) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (self.codigo, codigo, origem, agora(), duracao, status, max(len(valores) - 1, 0),
                             mensagem, para_json(valores) if status == "ok" else None))
                con.execute("DELETE FROM cargas WHERE obra = ? AND fonte = ? AND id NOT IN (SELECT id FROM cargas "
                            "WHERE obra = ? AND fonte = ? ORDER BY id DESC LIMIT 30)",
                            (self.codigo, codigo, self.codigo, codigo))
                self._registrar(con, usuario, "fonte.atualizar", {"fonte": codigo, "origem": origem, "status": status})
            relatorio.append({"fonte": codigo, "status": status, "mensagem": mensagem, "duracao_s": duracao})
        return relatorio

    def status_fontes(self) -> dict:
        _, resultados = self.base()
        fontes = []
        for fonte in FONTES:
            cargas = self.banco.todos("SELECT id, origem, iniciado_em, duracao_s, status, linhas, mensagem "
                                      "FROM cargas WHERE obra = ? AND fonte = ? ORDER BY id DESC LIMIT 10",
                                      self.codigo, fonte.codigo)
            ok = [c for c in cargas if c["status"] == "ok"]
            resultado = resultados[fonte.codigo]
            fontes.append({
                "codigo": fonte.codigo, "titulo": fonte.titulo, "aba": self.obra.aba(fonte),
                "ultima": cargas[0] if cargas else None,
                "ultima_ok": ok[0] if ok else None,
                "variacao_linhas": (ok[0]["linhas"] - ok[1]["linhas"]) if len(ok) > 1 else None,
                "registros": len(resultado.registros),
                "valor_total": round(self._valor_da_carga(fonte.codigo, resultado.registros), 2),
                "pendentes": len(resultado.pendentes),
                "ignoradas": resultado.ignoradas,
                "outra_empresa": {str(k): v for k, v in resultado.outra_empresa.items()},
                "classificavel": bool(fonte.chave),
                "historico": cargas,
            })
        caminho = self.obra.caminho_excel
        return {"graph_configurado": ClienteGraph.configurado() and bool(self.obra.graph_item_id),
                "fontes": fontes, "excel_disponivel": bool(caminho and caminho.exists()),
                "rubricas": self.nomes_rubricas() + ["Rendimentos ", "Aporte", "Aporte Holding",
                                        "Retorno de Aporte", "Retorno de Aporte Holding"]}

    @staticmethod
    def _valor_da_carga(codigo: str, registros: list) -> float:
        """Conferência da carga: soma dos valores; para saldos, o saldo do último mês lançado
        (último saldo de cada conta naquele mês), que é o que o Resumo usa."""
        if codigo != "saldos":
            return sum(r.valor for r in registros)
        if not registros:
            return 0.0
        return saldo_fim_de_mes(Base(saldos=registros), max(eomonth(r.data) for r in registros))

    def pendentes(self, codigo: str) -> list[dict]:
        _, resultados = self.base()
        if codigo not in resultados:
            raise ErroNegocio("Fonte inválida.")
        return resultados[codigo].pendentes

    def classificar(self, codigo: str, concat: str, classificacao: str, usuario: dict) -> None:
        fonte = FONTES_POR_CODIGO.get(codigo)
        if not fonte or not fonte.chave:
            raise ErroNegocio("Fonte sem classificação.")
        if not classificacao.strip():
            raise ErroNegocio("Informe a classificação.")
        with self.banco.transacao() as con:
            self._gravar_depara(con, codigo, concat, classificacao, usuario)
            self._registrar(con, usuario, "depara.classificar",
                            {"fonte": codigo, "concat": concat, "classificacao": classificacao})

    def _gravar_depara(self, con, codigo: str, concat: str, classificacao: str, usuario: dict) -> None:
        con.execute("INSERT INTO depara (obra, fonte, chave, concat, classificacao, atualizado_por, atualizado_em) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (obra, fonte, chave) DO UPDATE SET "
                    "classificacao = excluded.classificacao, atualizado_por = excluded.atualizado_por, "
                    "atualizado_em = excluded.atualizado_em",
                    (self.codigo, codigo, concat.casefold(), concat, classificacao, usuario["login"], agora()))

    # ---------------------------------------------------------------- processos (classificação)
    def _processos_da_fonte(self, codigo: str, depara: dict[str, dict[str, str]]) -> tuple[list[dict], dict | None]:
        """Processos da última carga válida da fonte e a própria carga (None = nunca carregada)."""
        carga = self._ultima_carga_ok(codigo)
        if not carga or not carga["dados"]:
            return [], carga
        return listar_processos(codigo, tabela_para_dicts(json.loads(carga["dados"])), depara.get(codigo, {}),
                                self.obra.empresa_spe, self.obra.obra_holding), carga

    def processos(self) -> dict:
        """Base de apoio da classificação: todos os processos das fontes de custos, classificados ou não,
        com as rubricas da viabilidade da obra como únicas opções de classificação."""
        depara = {k: montar_depara(v) for k, v in self.depara().items()}
        nomes = self.nomes_rubricas()
        validas = {chave_texto(n) for n in nomes}
        fontes = []
        for codigo in FONTES_DE_PROCESSOS:
            itens, carga = self._processos_da_fonte(codigo, depara)
            for item in itens:
                item["rubrica_valida"] = chave_texto(item["classificacao"]) in validas if item["classificacao"] else None
            fontes.append({"codigo": codigo, "titulo": FONTES_POR_CODIGO[codigo].titulo, "processos": itens,
                           "origem": carga["origem"] if carga else None,
                           "carga_em": carga["iniciado_em"] if carga else None})
        return {"fontes": fontes, "rubricas": nomes, "empresa_spe": self.obra.empresa_spe,
                "importacao_pdf": not self.obra.graph_item_id}

    def classificar_lote(self, codigo: str, concats: list[str], classificacao: str, usuario: dict) -> int:
        """Classifica vários processos de uma vez numa rubrica da viabilidade (vale a escolha de rubrica
        da obra, sem diferença de caixa ou espaços). Devolve quantos processos foram classificados."""
        if codigo not in FONTES_DE_PROCESSOS:
            raise ErroNegocio("Esta fonte não tem classificação de processos.")
        rubrica = next((n for n in self.nomes_rubricas() if chave_texto(n) == chave_texto(classificacao)), None)
        if not rubrica:
            raise ErroNegocio("Classifique apenas nas rubricas da viabilidade desta obra.")
        concats = list(dict.fromkeys(concats))
        if not concats:
            raise ErroNegocio("Selecione ao menos um processo.")
        if len(concats) > MAX_PROCESSOS_POR_LOTE:
            raise ErroNegocio(f"Classifique até {MAX_PROCESSOS_POR_LOTE} processos por vez.")
        existentes = {p["concat"] for p in self._processos_da_fonte(
            codigo, {k: montar_depara(v) for k, v in self.depara().items()})[0]}
        ausentes = [c for c in concats if c not in existentes]
        if ausentes:
            raise ErroNegocio(f"{len(ausentes)} processo(s) não estão mais nesta fonte (ex.: {ausentes[0]}). "
                              "Atualize a tela e tente de novo.")
        with self.banco.transacao() as con:
            for concat in concats:
                self._gravar_depara(con, codigo, concat, rubrica, usuario)
            self._registrar(con, usuario, "depara.classificar_lote",
                            {"fonte": codigo, "classificacao": rubrica, "quantidade": len(concats),
                             "processos": concats[:20]})
        return len(concats)

    def importar_relatorio_custos(self, conteudo: bytes, nome_arquivo: str, confirmar: bool, usuario: dict) -> dict:
        """Custos de uma obra sem base no ERP, vindos do relatório "Contas Pagas (por Data)" (PDF).

        Sem `confirmar` só lê e mostra o que seria importado. Confirmado, o relatório substitui a
        carga de Custos SPE da obra (o relatório é a fonte; a classificação já feita fica no DePara
        e vale de novo para os mesmos lançamentos). Só vale para obras sem arquivo no SharePoint."""
        if self.obra.graph_item_id:
            raise ErroNegocio("Esta obra lê os custos do arquivo do SharePoint. O relatório em PDF é para "
                              "obras sem base no ERP.")
        try:
            relatorio = ler_relatorio(conteudo)
        except ErroRelatorio as erro:
            raise ErroNegocio(str(erro)) from erro
        if len(relatorio.empresas) != 1:
            raise ErroNegocio("O relatório tem mais de uma empresa (" + ", ".join(map(str, relatorio.empresas))
                              + "). Exporte um relatório por empresa.")
        empresa, nome_empresa = next(iter(relatorio.empresas.items()))
        if self.obra.empresa_spe not in (None, empresa):
            raise ErroNegocio(f"O relatório é da empresa {empresa} ({nome_empresa}), mas a SPE desta obra é "
                              f"{self.obra.empresa_spe}. Confira o arquivo, ou ajuste a SPE em Configurar, "
                              "na tela inicial.")
        tabela = para_tabela(relatorio)
        avaliacao = normalizar("custos_spe", tabela_para_dicts(tabela),
                               montar_depara(self.depara().get("custos_spe", [])), empresa)
        fonte = FONTES_POR_CODIGO["custos_spe"]
        chaves = {chave_concat(fonte, l) for l in tabela_para_dicts(tabela)}
        anterior = self._ultima_carga_ok("custos_spe")
        chaves_anteriores = ({chave_concat(fonte, l) for l in tabela_para_dicts(json.loads(anterior["dados"]))}
                             if anterior and anterior["dados"] else set())
        resumo = {
            "arquivo": nome_arquivo, "empresa": {"codigo": empresa, "nome": nome_empresa},
            "obras": relatorio.obras, "paginas": relatorio.paginas,
            "periodo": {"inicio": relatorio.periodo[0], "fim": relatorio.periodo[1]},
            "lancamentos": len(relatorio.lancamentos), "valor_lido": relatorio.total_lido,
            "valor_relatorio": relatorio.total_relatorio, "conferido": relatorio.conferido,
            "divergencias": relatorio.divergencias, "problemas": relatorio.problemas[:10],
            "primeira_baixa": min(l.data_baixa for l in relatorio.lancamentos),
            "ultima_baixa": max(l.data_baixa for l in relatorio.lancamentos),
            "classificados": len(avaliacao.registros), "pendentes": len(avaliacao.pendentes),
            "valor_pendente": round(sum(p["TotalLiquido"] for p in avaliacao.pendentes), 2),
            "anterior": {"em": anterior["iniciado_em"], "linhas": anterior["linhas"], "origem": anterior["origem"]}
                        if anterior else None,
            "novos": len(chaves - chaves_anteriores), "removidos": len(chaves_anteriores - chaves),
            "define_spe": self.obra.empresa_spe is None,
        }
        if not confirmar:
            return {**resumo, "confirmado": False}
        if not relatorio.conferido:
            raise ErroNegocio("O relatório não fechou com os totais impressos nele; nada foi importado. "
                              "Confira o arquivo ou exporte-o de novo do Sienge.")
        with self.banco.transacao() as con:
            if self.obra.empresa_spe is None:        # a primeira importação define a SPE da obra
                con.execute("UPDATE obras SET config = ? WHERE codigo = ?",
                            (para_json(Servico._config_da_obra(replace(self.obra, empresa_spe=empresa))),
                             self.codigo))
            con.execute("INSERT INTO cargas (obra, fonte, origem, iniciado_em, duracao_s, status, linhas, "
                        "mensagem, dados) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (self.codigo, "custos_spe", "pdf", agora(), None, "ok", len(tabela) - 1,
                         f"{nome_arquivo} · {relatorio.periodo[0]:%d/%m/%Y} a {relatorio.periodo[1]:%d/%m/%Y}",
                         para_json(tabela)))
            con.execute("DELETE FROM cargas WHERE obra = ? AND fonte = ? AND id NOT IN (SELECT id FROM cargas "
                        "WHERE obra = ? AND fonte = ? ORDER BY id DESC LIMIT ?)",
                        (self.codigo, "custos_spe", self.codigo, "custos_spe", MAX_CARGAS_GUARDADAS))
            self._registrar(con, usuario, "fonte.importar_pdf",
                            {"fonte": "custos_spe", "arquivo": nome_arquivo, "lancamentos": len(tabela) - 1,
                             "valor": relatorio.total_lido, "empresa": empresa})
        return {**resumo, "confirmado": True}

    # ---------------------------------------------------------------- saldos bancários
    def listar_saldos(self) -> list[dict]:
        """Saldos da aba Saldo do SharePoint. Marca o lançamento usado como saldo de fim de
        mês de cada conta (o último do mês, como Consulta2[Coluna1] = 1)."""
        _, resultados = self.base()
        saldos = resultados["saldos"].registros
        ultimo = {}
        for x in saldos:
            k = (x.empresa, (x.conta or "").casefold(), eomonth(x.data))
            if k not in ultimo or x.data > ultimo[k]:
                ultimo[k] = x.data
        return [{"empresa": x.empresa, "conta": x.conta, "data": x.data, "saldo": x.saldo,
                 "fim_de_mes": x.data == ultimo[(x.empresa, (x.conta or "").casefold(), eomonth(x.data))]}
                for x in sorted(saldos, key=lambda x: (x.data, x.conta or ""), reverse=True)]

    # ---------------------------------------------------------------- setores e linhas
    def setores(self, incluir_inativos: bool = False) -> list[dict]:
        ativos = "" if incluir_inativos else "AND s.ativo = 1"
        setores = self.banco.todos(f"SELECT * FROM setores s WHERE s.obra = ? {ativos} ORDER BY ordem, nome",
                                   self.codigo)
        linhas = self.banco.todos("SELECT l.* FROM linhas_projecao l JOIN setores s ON s.id = l.setor_id "
                                  f"WHERE s.obra = ? {'' if incluir_inativos else 'AND l.ativo = 1'} "
                                  "ORDER BY l.ordem, l.nome", self.codigo)
        por_setor = defaultdict(list)
        for linha in linhas:
            por_setor[linha["setor_id"]].append(linha)
        return [{**s, "linhas": por_setor[s["id"]]} for s in setores]

    def salvar_setor(self, dados: dict, usuario: dict) -> int:
        codigo = str(dados.get("codigo", "")).strip().lower()
        nome = str(dados.get("nome", "")).strip()
        if not codigo.isalnum() or not nome:
            raise ErroNegocio("Código (letras/números) e nome são obrigatórios.")
        if codigo in auth.PAPEIS_RESERVADOS:
            raise ErroNegocio("Código reservado.")
        with self.banco.transacao() as con:
            if dados.get("id"):
                anterior = con.execute("SELECT codigo FROM setores WHERE id = ? AND obra = ?",
                                       (dados["id"], self.codigo)).fetchone()
                if not anterior:
                    raise ErroNegocio("Setor inválido.")
                con.execute("UPDATE setores SET codigo = ?, nome = ?, ativo = ?, ordem = ? WHERE id = ?",
                            (codigo, nome, int(dados.get("ativo", 1)), int(dados.get("ordem", 0)), dados["id"]))
                # O papel é comum às obras: só acompanha a renomeação se nenhuma outra obra usa o código antigo.
                outras = con.execute("SELECT 1 FROM setores WHERE codigo = ? AND obra <> ?",
                                     (anterior["codigo"], self.codigo)).fetchone()
                if anterior["codigo"] != codigo and not outras:
                    con.execute("UPDATE roles SET key = ?, name = ? WHERE key = ? AND NOT EXISTS "
                                "(SELECT 1 FROM roles WHERE key = ?)", (codigo, nome, anterior["codigo"], codigo))
                setor_id = dados["id"]
            else:
                setor_id = con.execute("INSERT INTO setores (obra, codigo, nome, ordem) VALUES (?, ?, ?, ?) RETURNING id",
                                       (self.codigo, codigo, nome, int(dados.get("ordem", 99)))).fetchone()["id"]
            criar_papel(con, codigo, nome, f"Setor {nome}", PERMISSOES_SETOR)
            self._registrar(con, usuario, "setor.salvar", dados)
        return setor_id

    def salvar_linha(self, dados: dict, usuario: dict) -> int:
        nome = str(dados.get("nome", "")).strip()
        rubrica = dados.get("rubrica")
        if not nome or rubrica not in self.nomes_rubricas():
            raise ErroNegocio("Nome e rubrica válida são obrigatórios.")
        if not self.banco.um("SELECT 1 FROM setores WHERE id = ? AND obra = ?", dados.get("setor_id"), self.codigo):
            raise ErroNegocio("Setor inválido.")
        with self.banco.transacao() as con:
            if dados.get("id"):
                if not con.execute("SELECT 1 FROM linhas_projecao l JOIN setores s ON s.id = l.setor_id "
                                   "WHERE l.id = ? AND s.obra = ?", (dados["id"], self.codigo)).fetchone():
                    raise ErroNegocio("Linha de projeção inválida.")
                con.execute("UPDATE linhas_projecao SET setor_id = ?, nome = ?, rubrica = ?, ordem = ?, "
                            "ativo = ? WHERE id = ?", (dados["setor_id"], nome, rubrica,
                                                       int(dados.get("ordem", 0)),
                                                       int(dados.get("ativo", 1)), dados["id"]))
                linha_id = dados["id"]
            else:
                linha_id = con.execute("INSERT INTO linhas_projecao (setor_id, nome, rubrica, ordem) "
                                       "VALUES (?, ?, ?, ?) RETURNING id",
                                       (dados["setor_id"], nome, rubrica,
                                        int(dados.get("ordem", 99)))).fetchone()["id"]
            self._registrar(con, usuario, "linha.salvar", dados)
        return linha_id

    # ---------------------------------------------------------------- projeção
    def _valores_projecao(self, mes: str | None = None) -> list[dict]:
        filtro = "AND p.mes = ?" if mes else ""
        return self.banco.todos("SELECT p.linha_id, p.mes, p.valor FROM projecoes p "
                                "JOIN linhas_projecao l ON l.id = p.linha_id JOIN setores s ON s.id = l.setor_id "
                                f"WHERE s.obra = ? {filtro}", *([self.codigo, mes] if mes else [self.codigo]))

    def grade_projecao(self, usuario: dict, hoje: date) -> dict:
        mes_atual = eomonth(hoje)
        meses = meses_entre(INICIO_LINHA_DO_TEMPO, MESES_LINHA_DO_TEMPO)
        valores = defaultdict(dict)
        for p in self._valores_projecao():
            valores[p["linha_id"]][p["mes"]] = p["valor"]
        setores = []
        for setor in self.setores():
            editavel = auth.pode_editar_setor(usuario, setor["codigo"])
            setores.append({**setor, "editavel": editavel, "linhas": [
                {**l, "valores": valores[l["id"]], "total": sum(valores[l["id"]].values())}
                for l in setor["linhas"]]})

        resumo = self.calcular("resumo", hoje)
        projetado_rubrica = defaultdict(float)
        for setor in setores:
            for linha in setor["linhas"]:
                projetado_rubrica[linha["rubrica"]] += linha["total"]
        rubricas = []
        for linha in resumo["linhas"]:
            if linha["grupo"] not in ("despesa", "custo"):
                continue
            realizado = (linha.get("pago_ate") or 0) + (linha.get("pago_mes") or 0)
            projetado = projetado_rubrica[linha["rubrica"]]
            rubricas.append({"rubrica": linha["rubrica"], "viabilidade": linha["viabilidade"],
                             "realizado": realizado, "a_pagar": linha["a_pagar"], "projetado": projetado,
                             "saldo": linha["viabilidade"] - realizado - linha["a_pagar"] - projetado})
        return {"meses": meses, "mes_atual": mes_atual,
                "pode_editar_passado": auth.permissoes(usuario)["projecao.editar_meses_passados"],
                "setores": setores, "rubricas": rubricas}

    def comparativo_projecao(self, mes: date, codigo_setor: str | None) -> dict:
        """Projetado por linha × lançamentos da base de custos (Custos SPE e NN's) no mês,
        nas rubricas das linhas do setor (ou de todos os setores, sem código)."""
        mes = eomonth(mes)
        setores = [s for s in self.setores() if not codigo_setor or s["codigo"] == codigo_setor]
        if codigo_setor and not setores:
            raise ErroNegocio("Setor inválido.")
        valores = {p["linha_id"]: p["valor"] for p in self._valores_projecao(mes.isoformat())}
        projetado = [{"setor": s["nome"], "linha": l["nome"], "rubrica": l["rubrica"],
                      "valor": valores.get(l["id"], 0)} for s in setores for l in s["linhas"]]
        rubricas = {chave_texto(p["rubrica"]): p["rubrica"] for p in projetado}

        base, _ = self.base()
        incorrido = []
        for fonte in ("custos_spe", "custos_nn"):
            for d in getattr(base, fonte):
                rubrica = rubricas.get(chave_texto(d.classificacao))
                if d.fim_mes == mes and rubrica:
                    incorrido.append({"fonte": FONTES_POR_CODIGO[fonte].titulo, "rubrica": rubrica,
                                      "fornecedor": d.fornecedor, "insumo": d.insumo, "processo": d.processo,
                                      "data": d.data_pagamento, "status": d.status, "valor": d.valor})
        incorrido.sort(key=lambda i: (i["rubrica"], i["data"] or mes, i["fornecedor"] or ""))
        pago = sum(i["valor"] for i in incorrido if texto_igual(i["status"], "Pago"))
        total_incorrido = sum(i["valor"] for i in incorrido)
        return {"mes": mes, "setor": codigo_setor or None, "projetado": projetado, "incorrido": incorrido,
                "totais": {"projetado": sum(p["valor"] for p in projetado), "incorrido": total_incorrido,
                           "pago": pago, "a_pagar": total_incorrido - pago}}

    def resumo(self, hoje: date) -> dict:
        """Resumo da obra; no modelo "custos" vem também o bloco do controle de custos."""
        resumo = self.calcular("resumo", hoje)
        if self.obra.modelo != "custos":
            return resumo
        gasto = self.comparativo_projecao(resumo["datas"]["mes_atual"], None)["totais"]
        return {**resumo, "modelo": "custos", "custos": controle_custos(resumo, gasto)}

    def dashboards(self, hoje: date) -> dict:
        """Séries da aba Dashboards (ver motor/dashboards.py)."""
        painel, resumo = self.calcular("painel", hoje), self.calcular("resumo", hoje)
        base, _ = self.base()
        projecoes = self.banco.todos("SELECT p.linha_id, p.mes, p.valor FROM projecoes p "
                                     "JOIN linhas_projecao l ON l.id = p.linha_id JOIN setores s ON s.id = l.setor_id "
                                     "WHERE s.obra = ? AND l.ativo = 1", self.codigo)
        return {"datas": {**resumo["datas"], "corte": painel["datas"]["corte"]},
                "exposicao": painel_dashboards.exposicao_de_caixa(painel),
                "recebimentos": painel_dashboards.recebimentos(base, resumo["datas"]["mes_atual"]),
                "setores": painel_dashboards.gasto_por_setor(base, self.setores(), projecoes),
                "custos": painel_dashboards.custos_por_rubrica(resumo),
                "participacao": resumo["participacao"],
                "ultima_atualizacao": resumo["ultima_atualizacao"]}

    def lancamentos_da_rubrica(self, rubrica: str, hoje: date) -> list[dict]:
        """Lançamentos classificados na rubrica que compõem as colunas pagas e a pagar do Resumo."""
        if rubrica not in self.nomes_rubricas():
            raise ErroNegocio("Rubrica desconhecida nesta obra.")
        base, _ = self.base()
        return lancamentos_da_rubrica(base, rubrica, hoje)

    def aportes(self, hoje: date) -> dict:
        """Aportes feitos até a data-base (ver motor/aportes.py)."""
        base, _ = self.base()
        return {**aportes_ate(base, hoje), "ultima_atualizacao": base.ultima_atualizacao,
                "participacao": self.premissas().participacao()}

    def salvar_projecao(self, itens: list[dict], usuario: dict, hoje: date) -> int:
        mes_atual = eomonth(hoje)
        linhas = {l["id"]: l for l in self.banco.todos(
            "SELECT l.id, l.nome, s.codigo FROM linhas_projecao l JOIN setores s ON s.id = l.setor_id "
            "WHERE s.obra = ? AND l.ativo = 1 AND s.ativo = 1", self.codigo)}
        pode_passado = auth.permissoes(usuario)["projecao.editar_meses_passados"]
        normalizados = []
        for item in itens:
            linha = linhas.get(item.get("linha_id"))
            if not linha:
                raise ErroNegocio("Linha de projeção inválida.")
            if not auth.pode_editar_setor(usuario, linha["codigo"]):
                raise ErroNegocio(f"Sem permissão para editar '{linha['nome']}'.")
            mes = como_data(item.get("mes"))
            if not mes or mes != eomonth(mes):
                raise ErroNegocio("Mês inválido.")
            if mes < mes_atual and not pode_passado:
                raise ErroNegocio("Meses anteriores ao atual não podem ser alterados.")
            normalizados.append((linha["id"], mes.isoformat(), float(item.get("valor") or 0)))
        with self.banco.transacao() as con:
            for linha_id, mes, valor in normalizados:
                if valor == 0:
                    con.execute("DELETE FROM projecoes WHERE linha_id = ? AND mes = ?", (linha_id, mes))
                else:
                    con.execute("INSERT INTO projecoes (linha_id, mes, valor, atualizado_por, atualizado_em) "
                                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(linha_id, mes) DO UPDATE SET "
                                "valor = excluded.valor, atualizado_por = excluded.atualizado_por, "
                                "atualizado_em = excluded.atualizado_em",
                                (linha_id, mes, valor, usuario["login"], agora()))
            self._registrar(con, usuario, "projecao.salvar",
                            [{"linha_id": l, "mes": m, "valor": v} for l, m, v in normalizados])
        return len(normalizados)

    # ---------------------------------------------------------------- migração do Excel
    def migrar_do_excel(self, caminho=None, importar_projecao: bool = True,
                        importar_viabilidade: bool = True) -> dict:
        """Carga inicial a partir da planilha da obra: DePara, fontes (inclusive saldos),
        viabilidade (coluna D do Resumo) e projeção (sem duplicidades)."""
        from .fontes.excel import ler_planilha
        caminho = caminho or self.obra.caminho_excel
        if not caminho or not caminho.exists():
            raise ErroNegocio(f"Planilha da obra {self.obra.nome} não encontrada.")
        if self.obra.empresa_spe is None:
            raise ErroNegocio(f"Cadastre a empresa SPE da obra {self.obra.nome} antes da carga da planilha.")
        planilha = ler_planilha(caminho)
        relatorio = {"obra": self.codigo, "depara": 0, "ignorados": {}}
        # DePara, viabilidade e projeção não têm a empresa nas linhas: se forem iguais aos de outra obra
        # (planilha copiada de outra obra), não entram — as obras não compartilham dados.
        depara_novo = {(codigo, str(concat).casefold(), classificacao)
                       for codigo, pares in planilha.depara.items() for concat, classificacao in pares
                       if concat is not None and classificacao_valida(classificacao) is not None}
        igual = self._obra_com_os_mesmos_dados("depara", depara_novo)
        if igual:
            relatorio["ignorados"]["depara"] = f"igual ao DePara da obra {igual}"
            planilha.depara = {}
        importados = 0
        with self.banco.transacao() as con:
            for codigo, pares in planilha.depara.items():
                for concat, classificacao in pares:
                    if concat is None or classificacao_valida(classificacao) is None:
                        continue                                  # #N/A e vazios ficam pendentes
                    con.execute("INSERT INTO depara (obra, fonte, chave, concat, classificacao, "
                                "atualizado_por, atualizado_em) VALUES (?, ?, ?, ?, ?, 'migracao', ?) "
                                "ON CONFLICT (obra, fonte, chave) DO NOTHING",
                                (self.codigo, codigo, str(concat).casefold(), str(concat), classificacao, agora()))
                    importados += 1
        self.atualizar_fontes("excel", None, tabelas_excel=planilha.tabelas)
        relatorio["depara"] = importados
        if importar_viabilidade and planilha.viabilidade:
            viabilidade = {(r, round(float(v), 2)) for r, v in planilha.viabilidade.items() if v}
            igual = self._obra_com_os_mesmos_dados("viabilidade", viabilidade)
            if igual:
                relatorio["ignorados"]["viabilidade"] = f"igual à viabilidade da obra {igual}"
            else:
                self.salvar_viabilidade(planilha.viabilidade, None)
                relatorio["viabilidade_total"] = round(sum(planilha.viabilidade.values()), 2)
        if importar_projecao:
            projecao = {(p.descricao.casefold(), p.data.isoformat(), round(p.valor, 2)) for p in planilha.projecao
                        if p.tipo == TIPO_PROJETADO and p.valor and p.descricao and p.data}
            igual = self._obra_com_os_mesmos_dados("projecao", projecao)
            if igual:
                relatorio["ignorados"]["projecao"] = f"igual à projeção da obra {igual}"
            else:
                relatorio["projecao"] = self._importar_projecao(planilha.projecao)
        return relatorio

    def _dados_da_obra(self, tipo: str, codigo: str) -> set:
        """DePara, viabilidade ou projeção de uma obra, no mesmo formato usado na carga da planilha."""
        if tipo == "depara":
            return {(l["fonte"], l["concat"].casefold(), l["classificacao"]) for l in self.banco.todos(
                "SELECT fonte, concat, classificacao FROM depara WHERE obra = ?", codigo)}
        if tipo == "viabilidade":
            return {(r, round(float(v), 2)) for r, v in (self.banco.parametro(codigo, "viabilidade", {}) or {}).items() if v}
        return {(l["nome"].casefold(), l["mes"], round(l["valor"], 2)) for l in self.banco.todos(
            "SELECT l.nome, p.mes, p.valor FROM projecoes p JOIN linhas_projecao l ON l.id = p.linha_id "
            "JOIN setores s ON s.id = l.setor_id WHERE s.obra = ? AND p.valor <> 0", codigo)}

    def _obra_com_os_mesmos_dados(self, tipo: str, novos: set) -> str | None:
        """Nome da outra obra que já tem metade ou mais destes dados (DePara, viabilidade ou projeção)."""
        if not novos:
            return None
        for outra in self.servico.obras(incluir_inativas=True):
            if outra.codigo == self.codigo:
                continue
            if len(novos & self._dados_da_obra(tipo, outra.codigo)) * 2 >= len(novos):
                return outra.nome
        return None

    def _importar_projecao(self, projecao: list[LinhaProjecao]) -> dict:
        """Importa as linhas "Projetado" da Projeção_2 para as linhas cadastradas da obra.

        A Projeção_2 tem blocos repetidos; para cada linha/mês vale a última ocorrência.
        Linhas sem correspondência e meses com valores conflitantes vão no relatório.
        """
        linhas = {l["nome"].casefold(): l for l in self.banco.todos(
            "SELECT l.* FROM linhas_projecao l JOIN setores s ON s.id = l.setor_id WHERE s.obra = ?", self.codigo)}
        escolhidos, conflitos, sem_linha = {}, [], defaultdict(float)
        for p in projecao:
            if p.tipo != TIPO_PROJETADO or not p.valor or not p.descricao:
                continue
            linha = linhas.get(p.descricao.casefold())
            if not linha:
                sem_linha[p.descricao] += p.valor
                continue
            chave = (linha["id"], p.data.isoformat())
            if chave in escolhidos and escolhidos[chave] != p.valor:
                conflitos.append({"linha": linha["nome"], "mes": p.data.isoformat(),
                                  "anterior": escolhidos[chave], "importado": p.valor})
            escolhidos[chave] = p.valor
        with self.banco.transacao() as con:
            for (linha_id, mes), valor in escolhidos.items():
                con.execute("INSERT INTO projecoes (linha_id, mes, valor, atualizado_por, atualizado_em) "
                            "VALUES (?, ?, ?, 'migracao', ?) ON CONFLICT (linha_id, mes) DO UPDATE SET "
                            "valor = excluded.valor, atualizado_por = excluded.atualizado_por, "
                            "atualizado_em = excluded.atualizado_em", (linha_id, mes, valor, agora()))
        return {"importados": len(escolhidos), "conflitos": conflitos,
                "sem_linha_cadastrada": dict(sem_linha)}
