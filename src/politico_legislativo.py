"""Enriquecimento restrito a candidatos com cadeia. Sem equivalência por nome de urna."""

import os
from datetime import date, datetime, timedelta

from src.politico_cadeia import linked
from src.politico_db import digest, record, rows
from src.politico_eleitoral import norm
from src.politico_geo import get

CAMARA = "https://dadosabertos.camara.leg.br/api/v2"
SENADO = "https://legis.senado.leg.br/dadosabertos"


def pages(path, **params):
    page = 1
    while True:
        data, url = get(CAMARA + path, pagina=page, itens=100, **params)
        for row in data["dados"]:
            yield row, url
        if not any(link["rel"] == "next" for link in data["links"]):
            return
        page += 1


def camara(db, batch, last):
    batch.snapshot("mandatos", "comissoes_membro")
    for key, candidate in linked(db).items():
        if not candidate["identidade"]:
            continue
        matches = {}
        for item, _ in pages(
            "/deputados",
            nome=candidate.get("nome_urna") or candidate["nome"],
            dataInicio=f"{candidate['ano']}-01-01",
            dataFim=date.today().isoformat(),
        ):
            batch.read += 1
            dep = str(int(item["id"]))
            data, url = get(CAMARA + "/deputados/" + dep)
            d = data["dados"]
            if (
                str(d["id"]) == dep
                and digest([norm(d["nomeCivil"]), d["dataNascimento"]]) == candidate["identidade"]
            ):
                matches[dep] = d["ultimoStatus"], url
        if len(matches) != 1:
            continue
        dep, (state, url) = matches.popitem()
        pid = "DEP-" + dep
        situation = state["situacao"]
        end = state.get("data") if norm(situation or "") == "fim de mandato" else None
        yield record(
            "mandatos",
            key + "|" + pid,
            "Câmara dos Deputados",
            url,
            casa="camara",
            candidato_id=key,
            parlamentar_id=pid,
            partido=state.get("siglaPartido") if situation == "Exercício" else None,
            situacao=situation,
            data_fim=end,
        )
        for c, ref in pages(f"/deputados/{dep}/orgaos"):
            if "comissao" not in norm(c["nomeOrgao"]):
                continue
            yield record(
                "comissoes_membro",
                digest([key, pid, c["idOrgao"], c["dataInicio"], c["codTitulo"]]),
                "Câmara dos Deputados",
                ref,
                casa="camara",
                candidato_id=key,
                parlamentar_id=pid,
                nome=c["nomeOrgao"],
                inicio=c["dataInicio"],
                fim=c.get("dataFim"),
            )


def senado(db, batch, last):
    batch.snapshot("mandatos", "comissoes_membro")
    candidates = linked(db)
    if not candidates:
        return
    current, _ = get(SENADO + "/senador/lista/atual.json")
    active = {
        r["IdentificacaoParlamentar"]["CodigoParlamentar"]
        for r in current["ListaParlamentarEmExercicio"]["Parlamentares"]["Parlamentar"]
    }
    legislature = max(
        int(r["Mandato"]["PrimeiraLegislaturaDoMandato"]["NumeroLegislatura"])
        for r in current["ListaParlamentarEmExercicio"]["Parlamentares"]["Parlamentar"]
    )
    listing, _ = get(SENADO + f"/senador/lista/legislatura/54/{legislature}.json")
    senators = {}
    for item in listing["ListaParlamentarLegislatura"]["Parlamentares"]["Parlamentar"]:
        person = item["IdentificacaoParlamentar"]
        senators[person["CodigoParlamentar"]] = norm(person["NomeCompletoParlamentar"])
    for key, candidate in candidates.items():
        matched = {}
        for code, name in senators.items():
            if not candidate["identidade"] or name != norm(candidate["nome"]):
                continue
            batch.read += 1
            base = SENADO + "/senador/" + str(int(code))
            response, url = get(base + ".json")
            person = response["DetalheParlamentar"]["Parlamentar"]
            identity = person["IdentificacaoParlamentar"]
            if (
                identity["CodigoParlamentar"] == code
                and digest(
                    [
                        norm(identity["NomeCompletoParlamentar"]),
                        person["DadosBasicosParlamentar"]["DataNascimento"],
                    ]
                )
                == candidate["identidade"]
            ):
                matched[code] = (identity, url, base)
        if len(matched) != 1:
            continue
        code, (identity, url, base) = matched.popitem()
        terms, ref = get(base + "/mandatos.json")
        periods = [
            ex
            for term in terms["MandatoParlamentar"]["Parlamentar"]["Mandatos"]["Mandato"]
            for ex in term.get("Exercicios", {}).get("Exercicio", [])
        ]
        if not periods:
            continue
        pid = "SEN-" + code
        end = max(periods, key=lambda x: x["DataInicio"]).get("DataFim")
        yield record(
            "mandatos",
            key + "|" + pid,
            "Senado Federal",
            ref,
            casa="senado",
            candidato_id=key,
            parlamentar_id=pid,
            identidade_url=url,
            partido=identity.get("SiglaPartidoParlamentar") if code in active else None,
            situacao="Exercício" if code in active else ("Exercício encerrado" if end else None),
            data_fim=None if code in active else end,
        )
        data, url = get(base + "/comissoes.json", ativo="s")
        for c in (
            data["MembroComissaoParlamentar"]["Parlamentar"].get("MembroComissoes", {}).get("Comissao", [])
        ):
            info = c["IdentificacaoComissao"]
            yield record(
                "comissoes_membro",
                digest([key, pid, info["CodigoComissao"], c["DataInicio"]]),
                "Senado Federal",
                url,
                casa="senado",
                candidato_id=key,
                parlamentar_id=pid,
                nome=info["NomeComissao"],
                inicio=c["DataInicio"],
                fim=c.get("DataFim"),
            )


def cam_votes(ids, start, end):
    for session, _ in pages("/votacoes", dataInicio=start, dataFim=end):
        vid = session["id"]
        url = CAMARA + "/votacoes/" + vid
        votes, ref = get(url + "/votos")
        choices = {
            "DEP-" + str(v["deputado_"]["id"]): v["tipoVoto"]
            for v in votes["dados"]
            if "DEP-" + str(v["deputado_"]["id"]) in ids
        }
        if not choices:
            continue
        details, _ = get(url)
        for prop in details["dados"]["proposicoesAfetadas"]:
            pid = str(int(prop["id"]))
            themes, link = get(CAMARA + "/proposicoes/" + pid + "/temas")
            if any(int(t["codTema"]) in {48, 51} for t in themes["dados"]):
                yield (
                    "camara",
                    "Câmara dos Deputados",
                    pid,
                    prop["ementa"],
                    link,
                    vid,
                    session["data"],
                    choices,
                    ref,
                )


def sen_votes(ids, start, end):
    sessions, ref = get(SENADO + "/votacao", dataInicio=start, dataFim=end)
    for session in sessions:
        if session["votacaoSecreta"] != "N" or not session.get("idProcesso"):
            continue
        choices = {
            "SEN-" + str(v["codigoParlamentar"]): v["descricaoVotoParlamentar"]
            for v in session["votos"]
            if "SEN-" + str(v["codigoParlamentar"]) in ids
        }
        if not choices:
            continue
        pid = str(int(session["idProcesso"]))
        prop, url = get(SENADO + "/processo/" + pid)
        if any(
            any(topic in norm(cls["descricaoHierarquia"]) for topic in ("meio ambiente", "fundiari"))
            for cls in prop["classificacoes"]
        ):
            yield (
                "senado",
                "Senado Federal",
                pid,
                prop["identificacao"],
                url,
                str(session["codigoSessaoVotacao"]),
                session["dataSessao"],
                choices,
                ref,
            )


def votacoes(db, batch, last):
    eligible = linked(db)
    ids = {m["parlamentar_id"] for m in rows(db, "mandatos") if m["candidato_id"] in eligible}
    batch.version = digest(sorted(ids))
    start = date.today() - timedelta(days=int(os.getenv("POLITICO_VOTOS_DIAS", "30")))
    if (
        last
        and db.execute(
            "SELECT versao FROM fontes_sincronizacao WHERE fonte='votacoes' AND fim=:last", {"last": last}
        )[0]["versao"]
        == batch.version
    ):
        start = datetime.fromisoformat(last).date() - timedelta(days=2)
    batch.snapshot("votos", since=start.isoformat())
    seen = set()
    while ids and start <= date.today():
        end = min(start + timedelta(days=6), date.today())
        for prefix, provider in (("DEP-", cam_votes), ("SEN-", sen_votes)):
            if not any(key.startswith(prefix) for key in ids):
                continue
            for house, source, pid, title, link, vid, day, votes, url in provider(ids, start, end):
                batch.read += 1
                key = house + ":" + pid
                if key not in seen:
                    seen.add(key)
                    yield record(
                        "proposicoes_ambientais",
                        key,
                        source,
                        link,
                        casa=house,
                        proposicao_id=key,
                        titulo=title,
                    )
                for member, vote in votes.items():
                    yield record(
                        "votos",
                        digest([key, vid, member]),
                        source,
                        url,
                        casa=house,
                        parlamentar_id=member,
                        proposicao_id=key,
                        data_evento=day,
                        posicao=vote,
                        votacao_id=vid,
                    )
        start = end + timedelta(days=1)
