// Aba Processos: base de apoio para classificar os lançamentos de custo nas rubricas da viabilidade
// da obra. Lista os processos (classificados ou não), filtra, classifica um a um ou em lote e, nas
// obras sem base no ERP, importa o relatório "Contas Pagas" em PDF.
import { api, carregando, erroToast, esc, fmt, modal, toast, trocouObra } from '../util.js';

const POR_PAGINA = 200;
const TAMANHO_MAXIMO_PDF = 3 * 1024 * 1024;     // o PDF vai em base64 (+33%) e a Vercel limita o corpo a 4,5 MB
const SITUACOES = [['', 'Todos'], ['pendente', 'Sem classificação'], ['classificado', 'Classificados']];

const estado = { fonte: null, situacao: 'pendente', busca: '', rubrica: '', limite: POR_PAGINA,
  selecionados: new Set(), versao: 0 };

const semAcento = (t) => String(t ?? '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();

function filtrar(processos) {
  const termo = semAcento(estado.busca).trim();
  return processos.filter((p) => {
    if (estado.situacao === 'pendente' && p.classificacao) return false;
    if (estado.situacao === 'classificado' && !p.classificacao) return false;
    if (estado.rubrica && p.classificacao !== estado.rubrica) return false;
    return !termo || semAcento(`${p.processo} ${p.documento} ${p.fornecedor} ${p.descricao} ${p.classificacao}`).includes(termo);
  });
}

const soma = (lista) => lista.reduce((a, p) => a + p.valor, 0);

function cartoes(fonte) {
  const todos = fonte.processos;
  const pendentes = todos.filter((p) => !p.classificacao);
  const invalidas = todos.filter((p) => p.rubrica_valida === false).length;
  return `<div class="kpis">
    <div class="card kpi"><p class="l">Processos</p><p class="v tab">${todos.length}</p><p class="h">${fmt.moeda(soma(todos))}</p></div>
    <div class="card kpi ${pendentes.length ? 'destaque' : ''}"><p class="l">Sem classificação</p><p class="v tab">${pendentes.length}</p>
      <p class="h">${fmt.moeda(soma(pendentes))}</p></div>
    <div class="card kpi"><p class="l">Classificados</p><p class="v tab">${todos.length - pendentes.length}</p>
      <p class="h">${fmt.moeda(soma(todos) - soma(pendentes))}</p></div>
    <div class="card kpi"><p class="l">Última carga</p><p class="v tab">${fonte.carga_em ? fmt.data(fonte.carga_em) : '—'}</p>
      <p class="h">${fonte.origem === 'pdf' ? 'Relatório em PDF' : fonte.origem === 'graph' ? 'SharePoint' : fonte.origem ? 'Excel' : 'Sem carga'}</p></div>
  </div>${invalidas ? `<div class="alert a-warning" style="margin-bottom:16px"><b>${invalidas} processo(s) classificados numa rubrica que não existe mais</b>
    <div>Eles não entram no relatório. Reclassifique na rubrica certa (filtre por "Classificados").</div></div>` : ''}`;
}

function linhaProcesso(p, dados, pode) {
  const marcado = estado.selecionados.has(p.concat);
  const opcoes = dados.rubricas.map((r) => `<option ${r === p.classificacao ? 'selected' : ''}>${esc(r)}</option>`).join('');
  const ficaFora = p.classificacao && p.rubrica_valida === false;
  const classificacao = pode
    ? `<select class="campo" data-classificar="${esc(p.concat)}" style="height:30px;min-width:190px" aria-label="Rubrica de ${esc(p.processo)}">
        <option value="">${p.classificacao && ficaFora ? esc(p.classificacao) + ' (inexistente)' : 'Classificar como…'}</option>${opcoes}</select>`
    : (p.classificacao ? esc(p.classificacao) : '<span class="muted">—</span>');
  return `<tr>${pode ? `<td class="proc-marca"><input type="checkbox" data-marca="${esc(p.concat)}" ${marcado ? 'checked' : ''} aria-label="Selecionar ${esc(p.processo)}" /></td>` : ''}
    <td class="first">${esc(p.processo)}${p.documento ? `<span class="rubrica-sub">${esc(p.documento)}</span>` : ''}</td>
    <td class="texto proc-texto">${esc(p.fornecedor || '—')}${p.descricao ? `<span class="rubrica-sub">${esc(p.descricao)}</span>` : ''}</td>
    <td>${fmt.data(p.data)}</td>
    <td><span class="badge ${/^pago$/i.test(p.status || '') ? 'b-success' : 'b-warning'}">${esc(p.status || '—')}</span></td>
    <td>${fmt.numero(p.valor)}</td>
    <td style="text-align:left">${classificacao}${p.origem === 'planilha' ? '<span class="rubrica-sub">da planilha</span>' : ''}</td></tr>`;
}

function tabela(fonte, dados, pode) {
  const lista = filtrar(fonte.processos);
  const visiveis = lista.slice(0, estado.limite);
  const marcadosNoFiltro = lista.filter((p) => estado.selecionados.has(p.concat)).length;
  const vazio = fonte.processos.length ? 'Nenhum processo com este filtro.'
    : 'Esta fonte ainda não tem lançamentos. Atualize as fontes em API\'s' + (dados.importacao_pdf ? ' ou importe o relatório em PDF.' : '.');
  return `<div class="sheet proc-tabela"><table><thead><tr>
      ${pode ? `<th class="proc-marca"><input type="checkbox" id="proc-todos" ${lista.length && marcadosNoFiltro === lista.length ? 'checked' : ''} aria-label="Selecionar todos do filtro" /></th>` : ''}
      <th class="first">Processo</th><th style="text-align:left">Fornecedor · descrição</th><th>Pagamento</th><th>Status</th><th>Valor</th>
      <th style="text-align:left">Rubrica da viabilidade</th></tr></thead>
    <tbody>${visiveis.map((p) => linhaProcesso(p, dados, pode)).join('')
      || `<tr><td class="first muted" colspan="${pode ? 7 : 6}">${esc(vazio)}</td></tr>`}
      ${lista.length ? `<tr class="grande">${pode ? '<td></td>' : ''}<td class="first">${lista.length} processo(s)</td><td colspan="3"></td><td>${fmt.numero(soma(lista))}</td><td></td></tr>` : ''}
    </tbody></table></div>
    ${lista.length > visiveis.length ? `<div class="row-flex" style="margin-top:12px;justify-content:center">
      <button class="btn secondary sm" id="proc-mais">Mostrar mais ${Math.min(POR_PAGINA, lista.length - visiveis.length)} (de ${lista.length - visiveis.length} restantes)</button></div>` : ''}`;
}

function barraLote(dados, lista) {
  const n = estado.selecionados.size;
  return `<div class="proc-lote ${n ? 'on' : ''}" id="proc-lote">
    <span><b>${n}</b> selecionado(s)${n ? ` · ${fmt.moeda(soma(lista.filter((p) => estado.selecionados.has(p.concat))))}` : ''}</span>
    <select class="campo" id="proc-lote-rubrica" style="height:32px;width:auto;min-width:200px"><option value="">Classificar selecionados como…</option>
      ${dados.rubricas.map((r) => `<option>${esc(r)}</option>`).join('')}</select>
    <button class="btn primary sm" id="proc-lote-ok" ${n ? '' : 'disabled'}>Classificar</button>
    <button class="btn ghost sm" id="proc-lote-limpar" ${n ? '' : 'disabled'}>Limpar seleção</button></div>`;
}

// ------------------------------------------------------------------ importação do PDF
const lerComoBase64 = (arquivo) => new Promise((ok, falha) => {
  const leitor = new FileReader();
  leitor.onload = () => ok(String(leitor.result).split(',')[1] || '');
  leitor.onerror = () => falha(new Error('Não foi possível ler o arquivo.'));
  leitor.readAsDataURL(arquivo);
});

function resumoImportacao(r) {
  const alertas = [];
  if (!r.conferido) {
    alertas.push(`<div class="alert a-error"><b>O relatório não fechou com os totais impressos nele</b>
      <div>Lido ${fmt.moeda(r.valor_lido)} · total do relatório ${r.valor_relatorio === null ? '—' : fmt.moeda(r.valor_relatorio)}.
      ${r.divergencias.length ? `Dias com diferença: ${r.divergencias.slice(0, 5).map((d) => fmt.data(d.data)).join(', ')}.` : ''}
      ${r.problemas.length ? esc(r.problemas[0]) : ''} Não é possível importar: exporte o relatório de novo do Sienge.</div></div>`);
  }
  if (r.define_spe) alertas.push(`<div class="alert a-info"><b>A SPE desta obra será a empresa ${esc(r.empresa.codigo)}</b><div>${esc(r.empresa.nome)}</div></div>`);
  if (r.anterior) {
    alertas.push(`<div class="alert a-warning"><b>Substitui a carga atual de Custos SPE</b>
      <div>Carga de ${fmt.dataHora(r.anterior.em)} (${r.anterior.linhas} linhas). ${r.novos} processo(s) novo(s) e ${r.removidos} que não estão neste relatório.
      As classificações já feitas continuam valendo para os mesmos processos.</div></div>`);
  }
  const l = (rotulo, valor) => `<dt>${rotulo}</dt><dd>${valor}</dd>`;
  return `<div class="grid" style="gap:12px;margin-top:12px">${alertas.join('')}
    <dl class="proc-resumo">
      ${l('Arquivo', esc(r.arquivo))}${l('Empresa', `${esc(r.empresa.codigo)} · ${esc(r.empresa.nome)}`)}
      ${l('Obra no relatório', esc(r.obras.join(', ') || '—'))}
      ${l('Período', `${fmt.data(r.periodo.inicio)} a ${fmt.data(r.periodo.fim)}`)}
      ${l('Baixas', `${fmt.data(r.primeira_baixa)} a ${fmt.data(r.ultima_baixa)}`)}
      ${l('Lançamentos', `${r.lancamentos} (${r.paginas} páginas)`)}
      ${l('Valor lido', `${fmt.moeda(r.valor_lido)} ${r.conferido ? '<span class="badge b-success">fecha com o relatório</span>' : ''}`)}
      ${l('Já classificados', `${r.classificados} lançamento(s)`)}
      ${l('A classificar', `${r.pendentes} lançamento(s) · ${fmt.moeda(r.valor_pendente)}`)}
    </dl></div>`;
}

async function escolherRelatorio(recarregar) {
  const entrada = document.createElement('input');
  entrada.type = 'file';
  entrada.accept = 'application/pdf,.pdf';
  entrada.onchange = async () => {
    const arquivo = entrada.files[0];
    if (!arquivo) return;
    if (arquivo.size > TAMANHO_MAXIMO_PDF) {
      toast('Arquivo grande demais', { tipo: 'error', texto: `Envie PDFs de até ${TAMANHO_MAXIMO_PDF / 1048576} MB. Exporte um período menor, se preciso.`, duracao: 7000 });
      return;
    }
    try {
      toast('Lendo o relatório…', { texto: arquivo.name, duracao: 2500 });
      const pdf_base64 = await lerComoBase64(arquivo);
      const corpo = (confirmar) => ({ nome_arquivo: arquivo.name, pdf_base64, confirmar });
      const previa = await api('/obra/importacoes/custos-pdf', { metodo: 'POST', corpo: corpo(false) });
      modal({
        titulo: 'Importar relatório de custos', conteudo: resumoImportacao(previa), fecharFora: false, rotuloFechar: 'Cancelar',
        acoes: previa.conferido ? [{ rotulo: 'Importar relatório', classe: 'primary', ao: async () => {
          try {
            const r = await api('/obra/importacoes/custos-pdf', { metodo: 'POST', corpo: corpo(true) });
            toast('Relatório importado', { texto: `${r.lancamentos} lançamentos · ${r.pendentes} a classificar.` });
            estado.situacao = 'pendente';
            recarregar();
          } catch (erro) { erroToast(erro); return false; }
        } }] : [],
      });
    } catch (erro) { erroToast(erro); }
  };
  entrada.click();
}

// ------------------------------------------------------------------ tela
export async function render(el, ctx) {
  if (trocouObra('processos')) Object.assign(estado, { fonte: null, situacao: 'pendente', busca: '', rubrica: '', limite: POR_PAGINA });
  const versao = ++estado.versao;
  const pode = Boolean(ctx.usuario.permissoes['fontes.classificar']);
  const podeImportar = Boolean(ctx.usuario.permissoes['fontes.atualizar']);
  el.innerHTML = `<div class="fade"><div class="cabecalho"><div><div class="eyebrow">Classificação · ${esc(ctx.obra.nome)}</div>
      <h2>Processos</h2><p>Classifique cada processo de custo numa rubrica da viabilidade da obra. A escolha vale para o relatório e para os próximos pagamentos do mesmo processo.</p></div>
      <div id="proc-acoes"></div></div>
    <div id="proc-conteudo">${carregando(8)}</div></div>`;
  let dados;
  try { dados = await api('/obra/processos'); } catch (erro) { erroToast(erro); return; }
  if (versao !== estado.versao) return;
  selecionarFonte(dados);
  const conteudo = el.querySelector('#proc-conteudo');
  if (dados.importacao_pdf && podeImportar) {
    el.querySelector('#proc-acoes').innerHTML = '<button class="btn secondary" id="proc-importar">Importar relatório (PDF)</button>';
    el.querySelector('#proc-importar').onclick = () => escolherRelatorio(() => render(el, ctx));
  }
  const desenhar = () => desenharFonte(conteudo, dados, pode, desenhar, () => render(el, ctx));
  desenhar();
}

function selecionarFonte(dados) {
  const comDados = dados.fontes.filter((f) => f.processos.length || f.origem);
  if (!dados.fontes.some((f) => f.codigo === estado.fonte)) estado.fonte = (comDados[0] || dados.fontes[0]).codigo;
}

function desenharFonte(conteudo, dados, pode, redesenhar, recarregar) {
  const fonte = dados.fontes.find((f) => f.codigo === estado.fonte);
  const lista = filtrar(fonte.processos);
  const rubricasUsadas = [...new Set(fonte.processos.map((p) => p.classificacao).filter(Boolean))].sort();
  conteudo.innerHTML = `${cartoes(fonte)}
    <div class="barra-ferramentas">
      <div class="row-flex">
        ${dados.fontes.length > 1 ? `<div class="segmentado" role="tablist" aria-label="Fonte">${dados.fontes.map((f) => `<button data-fonte="${f.codigo}" class="${f.codigo === fonte.codigo ? 'on' : ''}">${esc(f.titulo)}</button>`).join('')}</div>` : ''}
        <div class="segmentado" role="tablist" aria-label="Situação">${SITUACOES.map(([v, r]) => `<button data-situacao="${v}" class="${estado.situacao === v ? 'on' : ''}">${r}</button>`).join('')}</div>
      </div>
      <div class="row-flex">
        <select class="campo" id="proc-rubrica" style="height:32px;width:auto" aria-label="Filtrar por rubrica"><option value="">Todas as rubricas</option>
          ${rubricasUsadas.map((r) => `<option ${r === estado.rubrica ? 'selected' : ''}>${esc(r)}</option>`).join('')}</select>
        <input class="campo" id="proc-busca" type="search" placeholder="Buscar processo, fornecedor ou descrição" value="${esc(estado.busca)}" style="height:32px;width:260px" />
      </div></div>
    ${pode ? barraLote(dados, lista) : ''}
    <div id="proc-lista">${tabela(fonte, dados, pode)}</div>`;

  const refazerLista = () => {
    const alvo = conteudo.querySelector('#proc-lista');
    alvo.innerHTML = tabela(fonte, dados, pode);
    ligarLista(conteudo, fonte, dados, pode, redesenhar, refazerLista);
    if (pode) atualizarLote(conteudo, dados, filtrar(fonte.processos));
  };
  conteudo.querySelectorAll('[data-fonte]').forEach((b) => (b.onclick = () => { estado.fonte = b.dataset.fonte; estado.selecionados.clear(); estado.limite = POR_PAGINA; redesenhar(); }));
  conteudo.querySelectorAll('[data-situacao]').forEach((b) => (b.onclick = () => { estado.situacao = b.dataset.situacao; estado.limite = POR_PAGINA; redesenhar(); }));
  conteudo.querySelector('#proc-rubrica').onchange = (e) => { estado.rubrica = e.target.value; estado.limite = POR_PAGINA; redesenhar(); };
  conteudo.querySelector('#proc-busca').oninput = (e) => { estado.busca = e.target.value; estado.limite = POR_PAGINA; refazerLista(); };
  ligarLista(conteudo, fonte, dados, pode, redesenhar, refazerLista);
  if (pode) ligarLote(conteudo, fonte, dados, redesenhar, recarregar);
}

function atualizarLote(conteudo, dados, lista) {
  const barra = conteudo.querySelector('#proc-lote');
  if (barra) barra.outerHTML = barraLote(dados, lista);
}

function ligarLista(conteudo, fonte, dados, pode, redesenhar, refazerLista) {
  conteudo.querySelector('#proc-mais')?.addEventListener('click', () => { estado.limite += POR_PAGINA; refazerLista(); });
  if (!pode) return;
  const religarLote = () => { atualizarLote(conteudo, dados, filtrar(fonte.processos)); ligarLote(conteudo, fonte, dados, redesenhar); };
  conteudo.querySelector('#proc-todos')?.addEventListener('change', (e) => {
    for (const p of filtrar(fonte.processos)) e.target.checked ? estado.selecionados.add(p.concat) : estado.selecionados.delete(p.concat);
    refazerLista();
    ligarLote(conteudo, fonte, dados, redesenhar);
  });
  conteudo.querySelectorAll('[data-marca]').forEach((c) => (c.onchange = () => {
    c.checked ? estado.selecionados.add(c.dataset.marca) : estado.selecionados.delete(c.dataset.marca);
    religarLote();
  }));
  conteudo.querySelectorAll('[data-classificar]').forEach((s) => (s.onchange = async () => {
    if (!s.value) return;
    try {
      await api(`/obra/fontes/${fonte.codigo}/classificar-lote`, { metodo: 'POST', corpo: { concats: [s.dataset.classificar], classificacao: s.value } });
      const p = fonte.processos.find((x) => x.concat === s.dataset.classificar);
      Object.assign(p, { classificacao: s.value, origem: 'depara', rubrica_valida: true });
      toast('Processo classificado', { texto: `${p.processo} → ${s.value}`, duracao: 2000 });
      redesenhar();
    } catch (erro) { erroToast(erro); redesenhar(); }
  }));
}

function ligarLote(conteudo, fonte, dados, redesenhar) {
  const ok = conteudo.querySelector('#proc-lote-ok');
  const rubrica = conteudo.querySelector('#proc-lote-rubrica');
  conteudo.querySelector('#proc-lote-limpar').onclick = () => { estado.selecionados.clear(); redesenhar(); };
  ok.onclick = async () => {
    if (!rubrica.value) { toast('Escolha a rubrica', { tipo: 'warning', texto: 'Selecione a rubrica da viabilidade para os processos marcados.' }); return; }
    const concats = [...estado.selecionados];
    ok.disabled = true;
    try {
      const r = await api(`/obra/fontes/${fonte.codigo}/classificar-lote`, { metodo: 'POST', corpo: { concats, classificacao: rubrica.value } });
      for (const p of fonte.processos) if (estado.selecionados.has(p.concat)) Object.assign(p, { classificacao: rubrica.value, origem: 'depara', rubrica_valida: true });
      estado.selecionados.clear();
      toast(`${r.classificados} processo(s) classificados`, { texto: rubrica.value });
      redesenhar();
    } catch (erro) { ok.disabled = false; erroToast(erro); }
  };
}
