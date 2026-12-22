# Fontes, credenciais e atualização

## Satélites e séries ambientais

| Fonte | Acesso e uso |
| --- | --- |
| [INPE TerraBrasilis](https://terrabrasilis.dpi.inpe.br/geoserver/deter-amz/ows?service=WFS&request=GetCapabilities) | WFS público, sem chave. DETER usa `deter-amz:deter_amz`. PRODES anual é uma série distinta do alerta DETER. |
| [NASA FIRMS](https://firms.modaps.eosdis.nasa.gov/api/area/) | A API de área exige uma [MAP_KEY](https://firms.modaps.eosdis.nasa.gov/api/map_key/), em `NASA_FIRMS_KEY`. Retorna pontos de calor, data e potência radiativa. `NASA_API_KEY` é outra configuração, presente no código, e não é usada pelo fluxo FIRMS. |
| [Element 84 Earth Search](https://github.com/Element84/earth-search) | Catálogo STAC público `https://earth-search.aws.element84.com/v1`, coleção `sentinel-2-l2a`. A análise Sentinel-2 usa COGs públicos com bandas `red`, `nir` e `scl`. |
| [Copernicus Data Space](https://documentation.dataspace.copernicus.eu/APIs/STAC.html) | Catálogo público `https://stac.dataspace.copernicus.eu/v1`, coleção `sentinel-2-l2a`. Descobrir uma cena não concede acesso ao produto. O download protegido exige conta CDSE e token OAuth ou credenciais S3 conforme a interface usada. A autenticação de download CDSE não está implementada no GAIA. |
| [Microsoft Planetary Computer](https://planetarycomputer.microsoft.com/docs/concepts/sas/) | Consulta STAC pública. A leitura de blobs Sentinel-2 usa SAS temporário obtido via SDK `planetary-computer`. O fluxo normal dispensa chave Microsoft no catálogo. |
| [Google Earth Engine](https://developers.google.com/earth-engine/guides/auth) | Exige projeto Google Cloud registrado no Earth Engine, API habilitada e identidade com acesso. O conector legado aceita ADC ou `GEE_SERVICE_ACCOUNT_EMAIL` e `GEE_SERVICE_ACCOUNT_KEY` (caminho do JSON). GEE, Amazônia‑1, Landsat e MODIS ficaram sem validação de coleção, bandas e permissões de ponta a ponta. O fluxo regional operacional consulta DETER e FIRMS. |

Em 9 de dezembro de 2026 consultei os catálogos Earth Search, CDSE e Planetary Computer. Uma busca Earth Search retornou cena Sentinel-2 com as três bandas esperadas. Uma solicitação Range ao COG vermelho retornou HTTP 206. O próprio conector GAIA também interpretou cenas reais. A leitura agora usa intervalos HTTPS com fsspec, que respeita as configurações de rede do ambiente. Validei uma comparação de NDVI com uma cena de Rondônia e quatro referências históricas, com 80,2% de cobertura comparável na área de teste. O motor espectral também leu seis bandas reais do Earth Search e executou em modo threshold. O modo com pesos treinados requer o perfil ML e um checkpoint validado. Envio FIRMS com MAP_KEY, download CDSE e inferência completa Planetary Computer ficaram sem validação ao vivo.

## Aplicação e integrações opcionais

| Recurso | Credenciais e configuração |
| --- | --- |
| GAIA local | SQLite funciona sem senha. `SQLITE_PATH` é o caminho persistente. |
| API em produção | `GAIA_API_KEY` protege escritas e leituras restritas. Use `X-GAIA-API-Key`. O Cloud Run privado também exige identidade autorizada como Invoker. A main avaliada ainda não contém essa proteção do GAIA. |
| PostgreSQL / Cloud SQL | `DATABASE_URL` ou `DB_USER`, `DB_PASS`, `DB_NAME` e host/porta. No Cloud SQL via socket, use `CLOUD_SQL_CONNECTION_NAME` e conta de execução com Cloud SQL Client. DNS, endereço e nome do banco são parâmetros. |
| Secret Manager e deploy | Identidade de execução com acesso aos segredos necessários. A conta do build precisa gravar no Artifact Registry. O agendador precisa de uma identidade autorizada a executar o job. |
| Claude | `ANTHROPIC_API_KEY`, acesso ao modelo configurado e SDK. |
| CAR, HidroWeb e DataJud | As consultas públicas a CAR e HidroWeb não têm chave configurada no código. A busca auxiliar de processos DataJud usa `CNJ_API_KEY`. |
| Titularidades e análise política | Monte o acervo revisado no servidor e informe o caminho em `GAIA_VINCULOS_ARQUIVO`. Câmara e Senado são consultados via Dados Abertos. |
| Custódia | OpenTimestamps usa calendários públicos e `BITCOIN_RPC_URL` para validar prova em um nó Bitcoin mainnet. O RPC pode conter autenticação. Polygon precisa de `POLYGON_PRIVATE_KEY`, `POLYGON_CONTRACT`, RPC PoS (`POLYGON_RPC`) e saldo para taxas. O envio Bitcoin OP_RETURN direto não está implementado. |
| Modelos | `GAIA_MODELS` indica o caminho dos pesos. Modelos privados ou com acesso restrito precisam de autorização no respectivo registro. |

## Titularidades e vínculos políticos

`GAIA_VINCULOS_ARQUIVO` aponta para um arquivo JSON em UTF-8 com uma lista de registros conferidos. Mantenha o arquivo fora do Git e monte-o com acesso de leitura para o serviço. Cada registro exige `rede_id`, `tipo`, `fonte`, `referencia` do documento, `revisado_em` em formato ISO e `descricao`. Use os tipos abaixo.

| Tipo | Campos de vínculo |
| --- | --- |
| `titularidade` | `car_codigo`, `titular_ref` (identificador interno sem CPF/CNPJ em claro) e `titular_exibicao` (forma autorizada para exibição). Para titular que seja parlamentar, informe também `parlamentar_id`. |
| `doacao` | `car_codigo` e `titular_ref` iguais aos do registro de titularidade da mesma rede, além do `parlamentar_id` do destinatário. Consulte a prestação eleitoral do TSE e preserve a referência da campanha. |
| `imovel` | `car_codigo`, `titular_ref` e `parlamentar_id` iguais aos do registro de titularidade da mesma rede. Preserve a referência da declaração e a conferência do imóvel. |
| `voto`, `comissao` | `parlamentar_id` e referência do voto nominal ou da composição da comissão. O relatório só cruza esses registros com parlamentares ligados à rede por imóvel ou doação documentada. |

Consulte `GET /api/politico/parlamentares?nome=...&casa=camara&legislatura=54` para localizar o identificador oficial. A Câmara e o Senado aceitam legislaturas históricas. Para a legislatura atual, o Senado lista parlamentares em exercício. Use `DEP-<id>` ou `SEN-<id>` no acervo. O GAIA resolve os nomes com o órgão competente pelo identificador e apresenta as referências junto às evidências. Os pesos do método são 40% para doações, 30% para imóveis, 20% para votos e 10% para comissões. O score fica indisponível enquanto faltar uma metodologia de calibração com cobertura documentada.

O cruzamento exige as referências conferidas pelo operador. A API pública do DataJud fornece metadados processuais e a consulta por município ou classe processual é insuficiente para atribuir titularidade. [API pública DataJud](https://www.cnj.jus.br/sistemas/datajud/api-publica/)

## Atualização automática do DETER

O comando abaixo executa uma atualização e encerra. A primeira carga consulta 30 dias retroativos. Assim que essa janela é registrada com sucesso no banco, as próximas execuções consultam sete dias retroativos para cobrir publicações atrasadas. O banco deduplica por ID. Uma consulta válida sem alertas encerra com código 0. Falhas do provedor ou da persistência encerram com código diferente de 0, permitindo alerta ou nova tentativa pelo agendador.

```bash
python -m src.refresh_deter --days-back 7 --initial-days-back 30
```

Para uma instalação local, adicione ao crontab do usuário de serviço uma entrada diária às 06h no fuso do servidor, usando o mesmo banco da API. Substitua os caminhos pelos absolutos da instalação.

```cron
0 6 * * * cd /opt/gaia && ENV=local SQLITE_PATH=/opt/gaia/data/envmon.db /opt/gaia/.venv/bin/python -m src.refresh_deter --days-back 7 --initial-days-back 30 >> /opt/gaia/data/deter-refresh.log 2>&1
```

No [Cloud Run](https://cloud.google.com/run/docs/execute/jobs-on-schedule), crie um job com a imagem GAIA e o comando `python`, argumentos `-m,src.refresh_deter,--days-back,7,--initial-days-back,30`. Use o mesmo PostgreSQL/Cloud SQL da API e injete a senha pelo Secret Manager. Configure Cloud Scheduler com cron `0 6 * * *`, fuso `America/Sao_Paulo`, e POST com token OAuth da conta do agendador para `https://run.googleapis.com/v2/projects/PROJECT_ID/locations/REGION/jobs/JOB_NAME:run`. A conta precisa de Cloud Run Invoker no job. Monitore o resultado da execução do job no Cloud Run. O aceite do pedido HTTP pelo agendador só confirma o disparo.

FIRMS e Sentinel-2 continuam consultados sob demanda. A tarefa diária grava apenas alertas observados. A análise raster é executada sob demanda para a área selecionada.

## Avaliação da main 250f059

O commit de 8 de dezembro de 2026, pelo horário de São Paulo, alterou `src/api.py` e o HTML do dashboard. A suíte existente passou com 16 testes. A OpenAPI registrou 52 caminhos no ambiente de teste. As chamadas locais avaliaram as rotas disponíveis com SQLite e dados de demonstração. Escritas externas, serviços autenticados e rotas dependentes de rede ficaram fora desse teste.

- `/api/dashboard/data` retornou HTTP 200, mas `sandbox=true` e `sandbox=false` retornaram dados idênticos. ML, satélite e política retornaram campos nulos. O painel usa fallback local e os focos do agregado são fabricados com semente fixa.
- `/api/report/json`, `/api/fractal` e os dois envios de campo retornaram HTTP 500 na instalação de teste. As rotas de ML não entraram na OpenAPI sem PyTorch. `/api/satellite/analisar` respondeu HTTP 200 no sandbox.
- A main ainda aponta para `deter-amz:deter_public`, que não consta no catálogo WFS. A alternativa operacional usa `deter-amz:deter_amz`. O dashboard da main mantém séries e limites ilustrativos em código e o CSV versionado é de demonstração.
- O novo carregamento do dashboard é uma consulta HTTP no navegador. A ingestão da main tem disparo manual, sem configuração versionada de recorrência. A tarefa deste documento foi implementada sobre a branch operacional.

A rota de telemetria anterior do HidroWeb exigia token. A análise agora usa o [serviço histórico público da ANA](https://telemetriaws1.ana.gov.br/ServiceANA.asmx?op=HidroSerieHistorica) e seleciona o maior trecho diário contínuo com dados consistidos. Validei a leitura de Óbidos, Porto Velho e Itaituba. Em Óbidos a análise ao vivo retornou 2.191 dias de 2018 a 2023. O relatório informa a data-base e indica quando o horizonte da projeção já terminou. A disponibilidade e a data da última observação variam por estação.

O catálogo público SICAR/WFS lista camadas por UF. O conector consulta essas camadas e interpreta o esquema publicado. Validei a leitura e a persistência de dois imóveis do Pará em um banco descartável.

## Localizar documentos em fontes públicas

No painel de beneficiários, use **Pesquisa em fontes públicas**. Informe número público do processo, nome publicado ou código CAR. Município, UF ou assunto ajudam a reduzir homônimos. O painel prepara um link de busca no Jusbrasil e atalhos para as fontes oficiais. A consulta ao Jusbrasil é aberta pelo usuário e depende do acesso disponível no serviço.

1. Localize no Jusbrasil o número do processo e a decisão. Confira os dados na consulta oficial do tribunal. A página do DataJud ajuda a identificar os tribunais e oferece acesso aos metadados públicos.
2. Confirme o código CAR no SICAR e procure no processo ou em atos oficiais a matrícula e o cartório. Use a certidão do Registro de Imóveis para conferir titularidade e a data do vínculo.
3. Cruze o titular com os registros eleitorais do TSE. Use a aba Política para recuperar o identificador oficial antes de conferir votos nominais e comissões no período.
4. Registre apenas os vínculos revisados no acervo `GAIA_VINCULOS_ARQUIVO`. Preserve o número do processo, a decisão ou certidão consultada e a data da revisão. Um resultado de busca ou uma coincidência de nomes é uma pista.

O botão **Consultar SICAR** aceita o código CAR completo e usa `GET /api/car/imovel?codigo=...`. O GAIA determina a UF pelo código e consulta o WFS 2.0 oficial com o campo `cod_imovel` da camada estadual, publicado no esquema do serviço. O retorno inclui município, UF, área e situação cadastral. A camada pública consultada não inclui titular nem matrícula. O GAIA distingue código ausente da camada (404) e serviço indisponível (503). [Catálogo WFS do SICAR](https://geoserver.car.gov.br/geoserver/sicar/wfs?service=WFS&version=2.0.0&request=GetCapabilities) · [Filtros ECQL no GeoServer](https://docs.geoserver.org/stable/en/user/tutorials/cql/cql_tutorial.html)

## Dados eleitorais do TSE

Defina `GAIA_TSE_DB` para um arquivo SQLite em volume persistente acessível ao importador e ao backend. A carga importa bens, receitas e doadores originários da UF solicitada, de publicações com o esquema eleitoral adotado a partir de 2022.

```bash
python -m src.tse_import --ano 2024 --uf AC
```

Agende o comando no cron ou no agendador de jobs do ambiente para cada eleição e UF desejadas. O importador consulta os arquivos oficiais pela rede, compara a versão dos três CSVs e publica a carga em uma transação. Falhas preservam a versão anterior. A aba Política consulta a carga por ano, UF e `SQ_CANDIDATO`, com referência do CSV e data de importação. O cruzamento com a rede CAR usa o acervo documental revisado. [Portal de Dados Abertos do TSE](https://dadosabertos.tse.jus.br/)
