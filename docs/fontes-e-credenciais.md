# Fontes, credenciais e atualização

## Satélites e séries ambientais

| Fonte | Acesso e uso |
| --- | --- |
| [INPE TerraBrasilis](https://terrabrasilis.dpi.inpe.br/geoserver/deter-amz/ows?service=WFS&request=GetCapabilities) | WFS público, sem chave. DETER usa `deter-amz:deter_amz`. PRODES anual é uma série distinta do alerta DETER. |
| [NASA FIRMS](https://firms.modaps.eosdis.nasa.gov/active_fire/) | O GAIA aceita os CSVs públicos VIIRS da América do Sul sem chave. A [API de área](https://firms.modaps.eosdis.nasa.gov/api/area/) tem preferência quando `NASA_FIRMS_KEY` está configurada. Ambos retornam pontos de calor, data e potência radiativa. |
| [Element 84 Earth Search](https://github.com/Element84/earth-search) | Catálogo STAC público `https://earth-search.aws.element84.com/v1`, coleção `sentinel-2-l2a`. A análise Sentinel-2 usa COGs públicos com bandas `red`, `nir` e `scl`. |
| [Copernicus Data Space](https://documentation.dataspace.copernicus.eu/APIs/STAC.html) | Catálogo público `https://stac.dataspace.copernicus.eu/v1`, coleção `sentinel-2-l2a`. Descobrir uma cena não concede acesso ao produto. O download protegido exige conta CDSE e token OAuth ou credenciais S3 conforme a interface usada. A autenticação de download CDSE não está implementada no GAIA. |
| [Microsoft Planetary Computer](https://planetarycomputer.microsoft.com/api/data/v1/docs) | O GAIA consulta o catálogo STAC e a API pública de recortes GeoTIFF. Selecione `provedor=planetary_computer` e `sandbox=false` na análise Sentinel-2 ou no motor espectral. Esse fluxo dispensa chave Microsoft e acesso direto aos blobs. |
| [Google Earth Engine](https://developers.google.com/earth-engine/guides/auth) | Exige projeto Google Cloud registrado no Earth Engine, API habilitada e identidade com acesso. O conector legado aceita ADC ou `GEE_SERVICE_ACCOUNT_EMAIL` e `GEE_SERVICE_ACCOUNT_KEY` (caminho do JSON). GEE, Amazônia‑1, Landsat e MODIS ficaram sem validação de coleção, bandas e permissões de ponta a ponta. O fluxo regional operacional consulta DETER e FIRMS. |

O Earth Search entrega COGs públicos por intervalos HTTPS. No Planetary Computer, o GAIA recebe as bandas como recortes GeoTIFF e corrige o deslocamento radiométrico conforme a versão de processamento Sentinel-2. Em ambos, o NDVI usa as bandas vermelha e infravermelha próxima e uma máscara de classes de cena. O modo com pesos treinados requer o perfil ML e um checkpoint validado. A API FIRMS com MAP_KEY e o download CDSE seguem sem validação ao vivo.

Validei o fluxo do Planetary Computer com uma cena de Rondônia de 15 de julho de 2025 e quatro referências de julho de 2024. Houve cobertura comparável em 98,2% do recorte. O motor espectral processou seis bandas da mesma cena em modo de limiares. [Catálogo Sentinel-2 L2A](https://planetarycomputer.microsoft.com/dataset/sentinel-2-l2a)

## Aplicação e integrações opcionais

| Recurso | Credenciais e configuração |
| --- | --- |
| GAIA local | SQLite funciona sem senha. `SQLITE_PATH` é o caminho persistente. |
| API em produção | `GAIA_API_KEY` protege escritas e leituras restritas. Use `X-GAIA-API-Key`. O Cloud Run privado também exige identidade autorizada como Invoker. A main avaliada ainda não contém essa proteção do GAIA. |
| PostgreSQL / Cloud SQL | `DATABASE_URL` ou `DB_USER`, `DB_PASS`, `DB_NAME` e host/porta. No Cloud SQL via socket, use `CLOUD_SQL_CONNECTION_NAME` e conta de execução com Cloud SQL Client. DNS, endereço e nome do banco são parâmetros. |
| Secret Manager e deploy | Identidade de execução com acesso aos segredos necessários. A conta do build precisa gravar no Artifact Registry. O agendador precisa de uma identidade autorizada a executar o job. |
| Claude | `ANTHROPIC_API_KEY`, acesso ao modelo configurado e SDK. |
| CAR, HidroWeb e DataJud | As consultas públicas a CAR e HidroWeb não têm chave configurada no código. A busca DataJud usa `CNJ_API_KEY`. A análise real de beneficiários também exige uma base verificável de vinculação entre imóveis e titulares, que a chave DataJud não fornece. |
| Custódia | OpenTimestamps usa calendários públicos e `BITCOIN_RPC_URL` para validar prova em um nó Bitcoin mainnet. O RPC pode conter autenticação. Polygon precisa de `POLYGON_PRIVATE_KEY`, `POLYGON_CONTRACT`, RPC PoS (`POLYGON_RPC`) e saldo para taxas. O envio Bitcoin OP_RETURN direto não está implementado. |
| Modelos | `GAIA_MODELS` indica o caminho dos pesos. Modelos privados ou com acesso restrito precisam de autorização no respectivo registro. |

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

O fallback FIRMS tenta NOAA-21 e NOAA-20. O GAIA aceita arquivos públicos atualizados nas últimas seis horas e filtra os registros pelo horário UTC da observação e pelos limites da região. Um arquivo atual e válido sem focos na região retorna zero.

## Histórico anual do PRODES

Use `python -m src.deter_real --prodes 2024 2025` para carregar um intervalo inclusivo no cache SQLite indicado por `DETER_CACHE` (padrão `/tmp/gaia_deter_cache.db`). O GAIA consulta a camada anual do TerraBrasilis, disponível desde 2008, em páginas por UUID. Cada ano entra no cache após a conferência da contagem e da ordem dos registros. Uma nova execução reaproveita os anos já concluídos no mesmo dia UTC. Use um caminho persistente para reter o cache entre reinicializações. [Catálogo de dados do TerraBrasilis](https://terrabrasilis.dpi.inpe.br/downloads/)

O importador usa a área publicada pelo INPE. Quando a geometria não tem superfície recuperável, o registro mantém o ano, o identificador, a área e a localização aproximada, com sobreposição territorial indisponível. O painel DETER continua usando a ingestão de alertas diários.

## Avaliação da main 250f059

O commit de 8 de dezembro de 2026, pelo horário de São Paulo, alterou `src/api.py` e o HTML do dashboard. A suíte existente passou com 16 testes. A OpenAPI registrou 52 caminhos no ambiente de teste. As chamadas locais avaliaram as rotas disponíveis com SQLite e dados de demonstração. Escritas externas, serviços autenticados e rotas dependentes de rede ficaram fora desse teste.

- `/api/dashboard/data` retornou HTTP 200, mas `sandbox=true` e `sandbox=false` retornaram dados idênticos. ML, satélite e política retornaram campos nulos. O painel usa fallback local e os focos do agregado são fabricados com semente fixa.
- `/api/report/json`, `/api/fractal` e os dois envios de campo retornaram HTTP 500 na instalação de teste. As rotas de ML não entraram na OpenAPI sem PyTorch. `/api/satellite/analisar` respondeu HTTP 200 no sandbox.
- A main ainda aponta para `deter-amz:deter_public`, que não consta no catálogo WFS. A alternativa operacional usa `deter-amz:deter_amz`. O dashboard da main mantém séries e limites ilustrativos em código e o CSV versionado é de demonstração.
- O novo carregamento do dashboard é uma consulta HTTP no navegador. A ingestão da main tem disparo manual, sem configuração versionada de recorrência. A tarefa deste documento foi implementada sobre a branch operacional.

A rota de telemetria anterior do HidroWeb exigia token. A análise agora usa o [serviço histórico público da ANA](https://telemetriaws1.ana.gov.br/ServiceANA.asmx?op=HidroSerieHistorica) e seleciona o maior trecho diário contínuo com dados consistidos. Validei a leitura de Óbidos, Porto Velho e Itaituba. Em Óbidos a análise ao vivo retornou 2.191 dias de 2018 a 2023. O relatório informa a data-base e indica quando o horizonte da projeção já terminou. A disponibilidade e a data da última observação variam por estação.

O catálogo público SICAR/WFS lista camadas por UF. O conector consulta essas camadas e interpreta o esquema publicado. Validei a leitura e a persistência de dois imóveis do Pará em um banco descartável.
