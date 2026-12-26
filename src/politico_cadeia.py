"""Projeção pública. Só entra a cadeia completa, com prova atual de titularidade."""

import math
from collections import Counter, defaultdict
from datetime import date

from src.politico_db import META, digest, record, rows
from src.politico_eleitoral import LIMITE_PJ
from src.politico_geo import digest_geometry

AVISO = (
    "Doação registrada na Justiça Eleitoral é legal quando declarada. "
    "Este vínculo é um fato público e não prova irregularidade."
)
ROTULO = "indicador analítico"


def public(row, fields):
    return {key: row.get(key) for key in ("id", *META, *fields.split())}


def chains(db):
    owners = {r["imovel_id"]: r for r in rows(db, "titularidades") if r["cnpj"]}
    if not owners:
        return
    companies = {r["cnpj"]: r for r in rows(db, "proprietarios_pj") if r["razao_social"]}
    candidates = {r["id"]: r for r in rows(db, "parlamentares")}
    partners = defaultdict(list)
    for partner in rows(db, "socios_pj"):
        if partner["chave_socio"]:
            partners[partner["chave_socio"]].append(partner)
    donations = defaultdict(list)
    for table in ("doacoes_pj_candidato", "doacoes_pf_socio"):
        for pay in rows(db, table):
            if pay["candidato_id"] not in candidates or not pay["recibo"]:
                continue
            if table == "doacoes_pj_candidato":
                if pay["ano"] > LIMITE_PJ:
                    continue
                kind, confidence, partner = "pj_direto", "confirmado_na_fonte", None
            else:
                matches = partners[pay["chave_socio"]]
                partner = next((p for p in matches if p["cnpj"] == pay["cnpj"]), None)
                if not partner or pay["ano"] < 2016:
                    continue
                kind = "socio_pf"
                confidence = (
                    "revisao_humana"
                    if len(matches) > 1 or pay["confianca"] == "revisao_humana"
                    else "indicio"
                )
            donations[pay["cnpj"]].append((kind, confidence, partner, pay))
    for crossing in rows(db, "cruzamentos"):
        owner = owners.get(crossing["imovel_id"])
        if not owner or owner["cnpj"] not in companies or owner["cnpj"] not in donations:
            continue
        company = companies[owner["cnpj"]]
        parcel = next(rows(db, "imoveis", "id=:id", id=owner["imovel_id"]), None)
        is_embargo = crossing["evento_id"].startswith("IBAMA:")
        table = "embargos" if is_embargo else "alertas_deter"
        event = next(rows(db, table, "id=:id", id=crossing["evento_id"]), None)
        if not event or not parcel or crossing["metodo"] != "covers_unico" or crossing["sobreposicao"] != 1:
            continue
        if crossing["evento_hash"] != digest_geometry(event) or crossing["imovel_hash"] != digest_geometry(
            parcel
        ):
            continue
        if is_embargo and (
            event["situacao"] != "ativo" or not event.get("situacao_url") or event["tipo_documento"] == "CPF"
        ):
            continue
        for kind, confidence, partner, pay in donations[owner["cnpj"]]:
            yield (
                event,
                parcel,
                crossing,
                owner,
                company,
                partner,
                pay,
                candidates[pay["candidato_id"]],
                kind,
                confidence,
            )


def linked(db):
    return {chain[7]["id"]: chain[7] for chain in chains(db)}


def score(items):
    """Índice descritivo de 0 a 100. Sem inferência causal ou jurídica.

    Por recibo distinto, peso 1 para PJ e 0,25 para indício PF. Revisão = 0.
    Atualidade relativa ao ano da análise, com meia pontuação após 4 anos.
    40 pontos por cobertura (teto 10 imóveis embargados), 40 por montante
    (log10, teto R$ 1 milhão), 20 pela média ponderada de atualidade.
    """
    weights = {"confirmado_na_fonte": 1.0, "indicio": 0.25, "revisao_humana": 0}
    receipts, properties = {}, {}
    for item in items:
        donation = item["doacao"]
        weight = weights[item["confianca"]]
        key = (item["candidato"]["id"], donation["id_receita"])
        receipts[key] = (donation["valor_centavos"], donation["ano"], weight)
        if item["evento"]["id"].startswith("IBAMA:"):
            code = item["imovel"]["id"]
            properties[code] = max(properties.get(code, 0), weight)
    amount = sum(c * w for c, _, w in receipts.values()) / 100
    latest = date.today().year
    recent = sum(w / (1 + max(0, latest - y) / 4) for _, y, w in receipts.values()) / len(receipts)
    return round(
        40 * min(1, sum(properties.values()) / 10) + 40 * min(1, math.log10(1 + amount) / 6) + 20 * recent, 2
    )


def materialize(db, batch, last):
    batch.snapshot("vinculos", "indicadores_politicos")
    mandates, committees, votes, grouped = (defaultdict(list) for _ in range(4))
    for m in rows(db, "mandatos"):
        mandates[m["candidato_id"]].append(
            public(m, "casa parlamentar_id partido situacao data_fim identidade_url")
        )
    for c in rows(db, "comissoes_membro"):
        committees[c["candidato_id"]].append(public(c, "casa nome inicio fim"))
    propositions = {p["id"]: p for p in rows(db, "proposicoes_ambientais")}
    for v in rows(db, "votos"):
        if v["proposicao_id"] in propositions:
            votes[v["parlamentar_id"]].append(
                {
                    **public(v, "posicao data_evento proposicao_id"),
                    "proposicao": public(propositions[v["proposicao_id"]], "casa titulo"),
                }
            )
    for e, i, x, t, p, s, d, c, kind, confidence in chains(db):
        batch.read += 1
        cid = c["id"]
        chain = {
            "evento": public(e, "termo situacao situacao_url situacao_consulta classe data_evento area_ha"),
            "imovel": public(i, "codigo area_ha"),
            "cruzamento": public(x, "metodo sobreposicao"),
            "titularidade": public(t, "data_aquisicao consulta_documental sha256"),
            "empresa": public(p, "razao_social razao_social_url situacao data_abertura competencia"),
            "qsa": public(s, "competencia") if s else None,
            "doacao": public(d, "valor_centavos recibo id_receita ano cargo data_doacao"),
            "candidato": public(c, "ano nome sq_candidato partido_eleicao cargo uf"),
            "mandatos": mandates[cid],
            "comissoes": committees[cid],
            "votos": [v for m in mandates[cid] for v in votes[m["parlamentar_id"]]],
            "vinculo_tipo": kind,
            "confianca": confidence,
            "sintetico": False,
        }
        # Não incluir CNPJ embutido nas chaves naturais nem identificadores do QSA na UI.
        for field in ("empresa", "titularidade", "qsa"):
            if chain[field]:
                chain[field]["id"] = digest(chain[field]["id"])
        grouped[cid].append(chain)
        yield record(
            "vinculos",
            digest([e["id"], i["id"], t["id"], d["id"], cid]),
            d["fonte"],
            d["fonte_url"],
            evento_id=e["id"],
            imovel_id=i["id"],
            cnpj=t["cnpj"],
            titularidade_id=t["id"],
            doacao_id=d["id"],
            candidato_id=cid,
            vinculo_tipo=kind,
            confianca=confidence,
            data_evento=e["data_evento"],
            data_titular=t["data_consulta"],
            data_aquisicao=t["data_aquisicao"],
            data_doacao=d["data_doacao"],
            cadeia=chain,
        )
    for cid, items in grouped.items():
        yield record(
            "indicadores_politicos",
            cid,
            "GAIA · " + ROTULO,
            items[0]["candidato"]["fonte_url"],
            candidato_id=cid,
            score=score(items),
            rotulo=ROTULO,
            evidencias=digest(items),
        )


def analysis(db, status, rede_id=None):
    if not status["pronto"]:
        return {
            "status": status["status"],
            "progresso": status["progresso"],
            "POL_VINCULOS": None,
            "erro": status.get("erro"),
            "desatualizado": status["desatualizado"],
        }
    items, politicians = [], {}
    scores = {r["id"]: r["score"] for r in rows(db, "indicadores_politicos")}
    for v in rows(db, "vinculos", "imovel_id=:code OR evento_id=:code" if rede_id else "1=1", code=rede_id):
        chain = {**public(v, ""), **v["cadeia"], "desatualizado": status["desatualizado"]}
        c = chain["candidato"]
        chain["indicador_analitico"] = scores.get(c["id"])
        politicians[c["id"]] = {
            **c,
            "mandatos": chain["mandatos"],
            "sintetico": False,
            "vinculo_tipo": chain["vinculo_tipo"],
            "confianca": chain["confianca"],
            "indicador_analitico": chain["indicador_analitico"],
        }
        items.append(chain)
    for item in items:
        for key in (
            "evento",
            "imovel",
            "cruzamento",
            "titularidade",
            "empresa",
            "qsa",
            "doacao",
            "candidato",
        ):
            if item[key]:
                item[key].update({k: item[k] for k in ("vinculo_tipo", "confianca", "sintetico")})
    for pid, person in politicians.items():
        related = [v for v in items if v["candidato"]["id"] == pid]
        for field in ("vinculo_tipo", "confianca"):
            if len({v[field] for v in related}) > 1:
                person[field] = None
    return {
        "status": "ok",
        "sandbox": False,
        "sintetico": False,
        "aviso": AVISO,
        "rede_id": rede_id,
        "score": score(items) if items else None,
        "nivel": ROTULO,
        "desatualizado": status["desatualizado"],
        "atualizado_em": status["publicado_em"],
        "parlamentares": politicians,
        "parlamentares_vinculados": list(politicians.values()),
        "vinculos": items,
        "doacoes_identificadas": [i["doacao"] for i in items],
        "imoveis_sobrepostos": [i["imovel"] for i in items],
        "votos_contrarios": [],
        "hash_evidencia": digest(items),
        "componentes": {
            "doacao": {"evidencias": [i["doacao"] for i in items]},
            "imovel": {"evidencias": [i["imovel"] for i in items]},
            "voto": {"evidencias": [v for i in items for v in i["votos"]]},
            "comissao": {"evidencias": [m for i in items for m in i["comissoes"]]},
        },
        "por_confianca": dict(Counter(i["confianca"] for i in items)),
    }


def graph(result):
    if result["status"] != "ok":
        return result
    nodes, edges = {}, []
    for item in result["vinculos"]:
        prev = None
        kinds = ["evento", "imovel", "empresa"]
        if item["vinculo_tipo"] == "socio_pf":
            kinds.append("qsa")
        for kind in [*kinds, "doacao", "candidato"]:
            data = item[kind]
            key = kind + ":" + data["id"]
            meta = {k: item[k] for k in ("vinculo_tipo", "confianca", "sintetico", "desatualizado")}
            label = data.get("nome") or data.get("razao_social") or data["id"]
            if kind == "qsa":
                label = "Possível sócio de " + item["empresa"]["razao_social"]
            nodes[key] = {**data, **meta, "id": key, "tipo": kind, "label": label}
            if prev:
                edges.append(
                    dict(
                        **meta,
                        **{k: data[k] for k in META},
                        origem=prev,
                        destino=key,
                        tipo=item["vinculo_tipo"],
                        vinculo_id=item["id"],
                    )
                )
            prev = key
    return {**result, "nos": list(nodes.values()), "arestas": edges}


def _gerar_resumo_mpf(result):
    lines = [AVISO, "Correlação não é prova de irregularidade."]
    for v in result.get("vinculos", []):
        lines.append(f"{v['vinculo_tipo']} · {v['confianca']}")
        for key in (
            "evento",
            "imovel",
            "cruzamento",
            "titularidade",
            "empresa",
            "qsa",
            "doacao",
            "candidato",
            "mandatos",
            "comissoes",
            "votos",
        ):
            data = v[key] if isinstance(v[key], list) else [v[key]]
            for fact in data:
                if fact:
                    lines.append(
                        key
                        + " · "
                        + " · ".join(
                            f"{k} = {val}"
                            for k, val in fact.items()
                            if val is not None
                            and k not in {"hash_registro", "sintetico", "vinculo_tipo", "confianca"}
                        )
                    )
    return "\n".join(lines)
