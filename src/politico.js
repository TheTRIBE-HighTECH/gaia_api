// O servidor envia apenas a projeção pública. Nunca inserir conteúdo das fontes como HTML.
(() => {
  const root = document.getElementById('cadeias-politicas');
  if (!root) return;
  const money = new Intl.NumberFormat('pt-BR', {style: 'currency', currency: 'BRL'});
  const day = value => value ? value.slice(0,10).split('-').reverse().join('/') : 'não informada';
  function add(parent, tag, label) {
    const el = document.createElement(tag);
    el.textContent = label;
    parent.appendChild(el);
    return el;
  }
  function link(parent, row, label) {
    if (!row || !row.fonte_url?.startsWith('https://')) return;
    const a = add(parent, 'a', label || row.fonte + ' · ' + day(row.data_consulta));
    a.href = row.fonte_url;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
  }
  function render(data) {
    root.replaceChildren();
    const status = data.POL_STATUS || {};
    if (!data.POL_VINCULOS?.length) {
      if (status.status === 'populando') {
        add(root, 'p', 'Carga em andamento · ' + status.progresso.concluidas + ' de ' + status.progresso.total + ' etapas.');
      } else if (status.status === 'erro') {
        add(root, 'p', 'Falha na atualização das fontes. Não há publicação disponível.');
      } else if (root.dataset.demo) {
        add(root, 'p', 'DEMONSTRAÇÃO · dados sintéticos · Empresa Sintética A → Parlamentar Sintético 01');
      } else {
        add(root, 'p', status.status === 'ok' ? 'Nenhuma cadeia completa no recorte consultado.' : 'Aguardando carga das fontes oficiais.');
      }
      return;
    }
    const summary = data.POL_RESUMO;
    const refs = new Set();
    for (const item of data.POL_VINCULOS) {
      for (const r of [item.evento,item.imovel,item.titularidade,item.empresa,item.qsa,item.doacao,item.candidato,
                       ...item.mandatos,...item.comissoes,...item.votos]) if (r) refs.add(r.fonte);
    }
    add(root,'p','Dados de ' + [...refs].join(', ') + ', atualizados em ' + day(summary.atualizado_em));
    if (summary.desatualizado) add(root, 'strong', 'Dados desatualizados. Confira a data em cada fonte.');
    add(root,'p',summary.aviso);
    for (const v of data.POL_VINCULOS) {
      const {evento:e, imovel:i, titularidade:t, empresa:p, doacao:d, candidato:c} = v;
      const box = add(root,'details','');
      const partner = v.vinculo_tipo === 'socio_pf';
      const donor = partner ? 'possível sócio de ' + p.razao_social : p.razao_social;
      const origin = e.id.startsWith('IBAMA:') ? 'Embargo' : 'Alerta DETER';
      add(box,'summary', origin + ' · ' + i.codigo + ' → ' + donor + ' → ' +
          money.format(d.valor_centavos/100) + ' em ' + d.ano + ' → ' + c.nome);
      add(box,'p',v.confianca + ' · indicador analítico ' + v.indicador_analitico + '/100');
      if (partner) add(box,'p','Indício de correspondência no quadro societário. Pode haver homonímia. A doação foi de pessoa física.');
      add(box,'p','Doação em ' + day(d.data_doacao) + ' · ' + origin + ' em ' + day(e.data_evento) +
          ' · Aquisição em ' + day(t.data_aquisicao));
      function fact(text, ref) {
        const line = add(box,'p',text+' · ');
        link(line,ref);
        return line;
      }
      const event = fact(origin+' · '+e.id+(e.area_ha == null ? '' : ' · '+e.area_ha+' ha'),e);
      if (e.situacao_url) link(event,{fonte_url:e.situacao_url},' · situação em '+day(e.situacao_consulta));
      fact('Imóvel '+i.codigo+' · cobertura integral do polígono · '+v.cruzamento.metodo,i);
      fact('Titular PJ em '+day(t.data_consulta)+' · '+p.razao_social,t);
      const company = fact('Situação cadastral '+(p.situacao||'indisponível')+' · abertura em '+day(p.data_abertura),p);
      if (p.razao_social_url) link(company,{fonte_url:p.razao_social_url},' · razão social');
      if (v.qsa) fact('Quadro societário · competência '+v.qsa.competencia,v.qsa);
      fact('Recibo ou ID '+d.recibo+' · '+money.format(d.valor_centavos/100)+' · '+donor,d);
      fact(c.nome+' · '+c.cargo+' · '+c.sq_candidato+' · '+(c.partido_eleicao||'partido indisponível')+' em '+c.ano,c);
      for (const m of v.mandatos) fact([m.casa,m.situacao,m.partido,m.data_fim && 'Fim em '+day(m.data_fim)].filter(Boolean).join(' · '),m);
      for (const m of v.comissoes) fact(m.nome,m);
      for (const vote of v.votos) {
        const row = fact(day(vote.data_evento)+' · '+vote.posicao+' · '+vote.proposicao_id,vote);
        link(row,vote.proposicao,' · '+vote.proposicao.titulo);
      }
    }
  }
  window.renderPolitico = render;
  if (root.dataset.demo) {
    fetch('/api/dashboard/data?days=1',{cache:'no-store'}).then(r => {
      if (!r.ok) throw new Error();
      return r.json();
    }).then(render).catch(() => render({POL_STATUS:{status:'erro'}}));
  }
})();
