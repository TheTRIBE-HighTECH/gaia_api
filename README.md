# GAIA API

API de monitoramento ambiental da Amazônia com ingestão de alertas DETER/INPE, relatórios e registros de fiscalização de campo. O backend usa FastAPI e armazena os alertas, a proveniência, os autos e as fotos em SQLite ou PostgreSQL. As rotas de análise e as interfaces web são servidas pelo mesmo processo.

## Rodar localmente

Use Python 3.12 e execute os comandos na raiz do repositório em um terminal Bash ou Zsh.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
mkdir -p data
export ENV=local SQLITE_PATH="$PWD/data/envmon.db"
python -m pytest -q
python -m uvicorn src.api:app --host 127.0.0.1 --port 8080
```

Para executar também os testes de OpenTimestamps, instale `requirements-integrations.txt`. Para testar PostgreSQL, defina `GAIA_TEST_POSTGRES_URL` com a conexão de um banco de testes em que o usuário tenha permissão para criar esquemas temporários.

Abra `/docs` para experimentar a API, `/dashboard` para acessar o painel DETER e `/field` para o aplicativo de campo. O navegador precisa de HTTPS ou `localhost` para usar a câmera e o service worker.

Em outro terminal, use o modo `sandbox` para validar a API sem depender do INPE.

```bash
GAIA_URL=http://localhost:8080
curl -fsS "$GAIA_URL/health"
curl -fsS "$GAIA_URL/ready"
curl -fsS -X POST "$GAIA_URL/api/ingest?sandbox=true"
curl -fsS "$GAIA_URL/api/summary?sandbox=true&days=30"
curl -fsS "$GAIA_URL/api/report/json?sandbox=true"
```

`/health` indica que o processo está servindo HTTP. `/ready` verifica o banco e a configuração necessária para atender requisições. A ingestão com `sandbox=true` grava alertas simulados identificados no banco. Consultas de alertas excluem esses registros por padrão. Em `/api/report/json` e `/api/report/wwf`, `sandbox=true` gera um relatório de demonstração, e o modo padrão usa alertas reais já persistidos. `POST /api/ingest?days_back=7` consulta o DETER/INPE e retorna o resultado da execução. A ingestão real requer acesso ao serviço externo.

O aplicativo de campo guarda missões e a fila no navegador, inclusive após recarregar a página offline. Informe a chave da API na aba de sincronização quando o servidor a exigir. A rota `POST /api/field/photo` recebe o arquivo JPEG, PNG ou WebP (até 10 MiB), no campo `file`, e os metadados como JSON no campo `payload` do `multipart/form-data`. Envie as fotos antes do auto que as referencia. `POST /api/field/auto` recebe `payload`, com o JSON original em uma string, e `hash`, com o SHA-256 hexadecimal dos bytes UTF-8 dessa string. Com a mesma chave, `GET /api/field/photo/{id}` devolve os bytes originais e `GET /api/field/auto/{id}` devolve o JSON original e seu hash. Reenvios idênticos são aceitos e o mesmo identificador com conteúdo divergente retorna HTTP 409. Use **Authorize** em `/docs` para informar a chave.

A sincronização confirma o armazenamento no banco. A ancoragem externa é solicitada separadamente em `POST /api/custody/ancorar`. Consulte o estado da prova antes de tratar o registro como confirmado.

## Atualizar uma instalação existente

Faça backup do banco antes da primeira inicialização. A migração preserva os alertas existentes e separa os registros de demonstração e de procedência incerta. Se o banco tiver tabelas de campo no formato antigo, a migração as arquiva com os sufixos `_legacy` e cria tabelas que guardam os bytes e hashes originais. Fotos antigas que tinham apenas metadados continuam no arquivo legado. Atualize os clientes de campo para o contrato de envio acima.

## Configuração

| Variáveis | Uso |
| --- | --- |
| `ENV` | `local` por padrão. Use `production` no deploy. |
| `DB_BACKEND`, `SQLITE_PATH` | `auto` usa SQLite localmente e PostgreSQL em produção. Defina `sqlite` ou `postgresql` para escolher explicitamente. O arquivo local padrão é `envmon.db`. |
| `DATABASE_URL` | URL do PostgreSQL. Pode substituir as variáveis `DB_*` de conexão. |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASS` | Parâmetros do PostgreSQL. Os padrões são `127.0.0.1`, `5432`, `envmon` e `envmon` para host, porta, banco e usuário. |
| `CLOUD_SQL_CONNECTION_NAME` | Nome `projeto:região:instância` para conexão por socket no Cloud Run. |
| `DETER_WFS_LAYER` | Camada DETER do TerraBrasilis. A padrão é `deter-amz:deter_amz`. |
| `GAIA_API_KEY` | Chave para requisições de escrita e leituras restritas sob `/api`, incluindo autos e fotos. É obrigatória para habilitar essas rotas em produção. Envie pelo cabeçalho `X-GAIA-API-Key`. |
| `GAIA_CORS_ORIGINS` | Origens permitidas para clientes de outros domínios, separadas por vírgula. O dashboard e o app de campo usam a origem da API. |

## Integrações opcionais

`requirements.txt` instala o backend, a ingestão DETER e os fluxos básicos de análise e campo. Instale os perfis adicionais no ambiente que executará a integração correspondente.

| Arquivo | Recursos | Configuração externa |
| --- | --- | --- |
| `requirements-satellite.txt` | Leitura de imagens Sentinel-2 com Rasterio, fsspec, scikit-image e STAC | Permita acesso ao catálogo Earth Search e aos arquivos COG das cenas. Informe `NASA_FIRMS_KEY` para habilitar os focos FIRMS nas consultas regionais `/api/gaia`. |
| `requirements-ml.txt` | Dependências de satélite, PyTorch, modelos de segmentação, STAC e Hugging Face | Configure os pesos do modelo para a inferência treinada e permita acesso aos catálogos e aos arquivos das imagens. Use uma instalação PyTorch compatível com a CPU ou a GPU do ambiente. |
| `requirements-integrations.txt` | SDKs da Anthropic, OpenTimestamps, Polygon e Earth Engine | Configure `ANTHROPIC_API_KEY` para análise assistida. A Polygon depende de `POLYGON_RPC`, `POLYGON_CONTRACT` e `POLYGON_PRIVATE_KEY`, além de acesso à rede e saldo da conta para enviar transações. A verificação de provas OpenTimestamps na GAIA requer `BITCOIN_RPC_URL` de um nó Bitcoin mainnet sincronizado. |

As consultas regionais `/api/gaia` informam a disponibilidade de DETER e FIRMS separadamente. O DETER usa a área geodésica do polígono quando a fonte deixa de fornecer uma área total. O FIRMS fornece pontos de calor. A análise Sentinel-2 real compara a vegetação com cenas históricas válidas. Os quatro detectores temáticos de satélite operam no sandbox.

O campo `sandbox` identifica simulações. O painel `/dashboard` lista alertas DETER já persistidos, separados por período, e mostra o resultado da última atualização. O painel `/dashboard/demo` rotula simulações. A análise política publica apenas cadeias com documentação e mantém a demonstração separada. A análise real de beneficiários depende de uma fonte verificável de vinculação entre imóveis e titulares. A análise de IA em modo real usa alertas DETER já persistidos e informa quais outras camadas estão indisponíveis. A hidrologia calcula métricas da vazão observada quando a fonte responde e sinaliza quando falta uma série de desmatamento da bacia. Classificações heurísticas e cruzamentos geográficos aproximados servem à triagem.

Bancos auxiliares e caches de integrações com caminho em `/tmp` são locais à instância do Cloud Run. Para reter registros de ancoragem entre reinicializações, configure `CUSTODY_DB` em um volume persistente que suporte SQLite.

## Docker

```bash
docker build -t gaia-api:local .
docker run --rm -p 127.0.0.1:8080:8080 \
  --mount source=gaia-data,target=/data gaia-api:local
```

O contêiner roda sem privilégios de root, respeita `PORT` e grava o SQLite em `/data/envmon.db`. O volume `gaia-data` conserva os registros entre execuções. Para incluir uma integração, passe o arquivo de requisitos correspondente no argumento de build `GAIA_REQUIREMENTS`.

## Cloud Build e Cloud Run

Crie ou selecione um repositório do Artifact Registry e um banco PostgreSQL no Cloud SQL. O usuário do banco precisa de permissão para criar tabelas e índices no esquema da aplicação durante a inicialização. A conta usada pelo Cloud Build precisa publicar imagens no repositório. A conta do serviço Cloud Run precisa ter acesso à instância como **Cloud SQL Client** e aos segredos da aplicação como **Secret Manager Secret Accessor**. Crie os segredos `gaia-db-password` e `gaia-api-key` antes de implantar.

Defina `PROJECT_ID`, `REGION`, `REPOSITORY`, `SQL_INSTANCE`, `RUN_SERVICE_ACCOUNT`, `DB_NAME` e `DB_USER` com os valores do ambiente. Envie o build da raiz do repositório com a configuração em `infra/cloudbuild.yml`.

```bash
TAG=$(git rev-parse --short HEAD)
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPOSITORY}/gaia-api:${TAG}"

gcloud builds submit --project "$PROJECT_ID" --config infra/cloudbuild.yml \
  --substitutions="_REGION=${REGION},_REPOSITORY=${REPOSITORY},_TAG=${TAG}" .
```

O Cloud Build publica a imagem no Artifact Registry. Implante a imagem no Cloud Run com acesso controlado por IAM.

```bash
gcloud run deploy gaia-api --project "$PROJECT_ID" --region "$REGION" \
  --image "$IMAGE" --port 8080 --no-allow-unauthenticated \
  --service-account "$RUN_SERVICE_ACCOUNT" \
  --add-cloudsql-instances "$SQL_INSTANCE" \
  --set-env-vars "ENV=production,DB_BACKEND=postgresql,DB_NAME=${DB_NAME},DB_USER=${DB_USER},CLOUD_SQL_CONNECTION_NAME=${SQL_INSTANCE}" \
  --set-secrets "DB_PASS=gaia-db-password:latest,GAIA_API_KEY=gaia-api-key:latest" \
  --startup-probe "httpGet.path=/ready,httpGet.port=8080,periodSeconds=4,timeoutSeconds=3,failureThreshold=12"
```

Valide `/ready` com uma identidade que tenha a função **Cloud Run Invoker**. Para operações de escrita e leitura de evidências, envie também a chave da aplicação. Autos e fotos ficam no PostgreSQL configurado para o serviço.

[Fontes, credenciais e atualização automática](docs/fontes-e-credenciais.md)

### API e atualização do DETER no mesmo host

Execute `docker compose up --build`. O Compose inicia a API em `http://127.0.0.1:8080` e um worker DETER que compartilha o banco no volume `gaia-data`. Assim que a API fica saudável, o worker consulta os últimos 30 dias retroativos (`DETER_INITIAL_DAYS_BACK`). Depois que essa janela é confirmada no banco, o worker consulta sete dias retroativos a cada 24 horas (`DETER_INTERVAL_MINUTES`). Falhas são repetidas em até 15 minutos. Use uma única instância desse worker por instalação.

Coloque as chaves opcionais em `.env.local`. O Compose instala o perfil Sentinel-2 por padrão, com análise espectral disponível sem pesos de um modelo treinado. `GAIA_REQUIREMENTS=requirements.txt` seleciona a instalação básica. Para avaliar uma data histórica no modo observado, consulte `/api/satellite/analisar?sandbox=false&lat=-9.5&lon=-63.05&estado=RO&raio_km=0.25&dias_back=20&data_referencia=2025-07-15`. A disponibilidade de cenas comparáveis e a cobertura sob nuvens variam por área e data.

## Fontes e limitações

### Motor político

Verificação em 26/12/2026. O painel cruza eventos ambientais, imóveis, titularidade de pessoa jurídica e receitas eleitorais. Um termo de embargo identifica o embargado. O CNPJ nesse termo serve para pesquisar o cadastro da empresa. A propriedade atual exige um documento independente que identifique expressamente o titular e o imóvel na data consultada. Um alerta DETER também exige essa prova. A ausência de cadeia completa significa cobertura insuficiente para publicação.

**Doação registrada na Justiça Eleitoral é legal quando declarada. Este vínculo é um fato público e não prova irregularidade.** A página informa as datas separadas. Uma aquisição, uma participação societária ou um embargo podem ser posteriores à campanha. O sistema não determina se alguém já era sócio ou proprietário no dia da doação. Uma correspondência parcial de identidade continua sujeita a revisão.

| Fonte e documentação | Uso, cobertura e condições |
| --- | --- |
| [Ibama, metadados PAMGIA](https://pamgia.ibama.gov.br/portal/sharing/rest/content/items/06bafb00ae4048108f91f7d040899e08?f=json) e [camada pública](https://pamgia.ibama.gov.br/server/rest/services/01_Publicacoes_Bases/adm_embargos_ibama_a/FeatureServer/0?f=pjson) | O portal antigo de dados abertos indicou migração para dados.gov.br. A camada oficial usa ArcGIS REST, `query`, `where`, `outFields`, `outSR=4326` e paginação. O campo `sit_desmatamento` classifica a ocorrência. A vigência jurídica fica nula até existir prova. `ativo` também controla a presença no recorte. Um registro retirado é inativado sem concluir que houve desembargo. Sem sequencial, usa-se o objectid da camada, sem confirmar o termo. A ficha consultada não detalha licença específica. Atribuir ao Ibama. |
| [INPE, TerraBrasilis](https://terrabrasilis.dpi.inpe.br/citacoes-e-licenca-de-uso/) e [WFS](https://terrabrasilis.dpi.inpe.br/geoserver/ows?service=WFS&request=GetCapabilities) | Citar INPE, Coordenação-Geral de Ciências da Terra, Programa de Monitoramento dos Biomas Brasileiros, data e camada. CC BY-SA 4.0. WFS 2.0, `GetFeature`, `CQL_FILTER`, `count` e `startIndex`. DETER-AMZ usa `gid`, `view_date`, `areamunkm` em km² e geometria. PRODES anual opcional usa `uuid`, `year` e `area_km` como contexto separado. A cobertura é a da camada amazônica nas UFs solicitadas. |
| [SICAR, esquema WFS](https://geoserver.car.gov.br/geoserver/sicar/wfs?service=WFS&version=2.0.0&request=DescribeFeatureType&typeNames=sicar:sicar_imoveis_pa) e [SIGEF privado do Incra via Ibama](https://pamgia.ibama.gov.br/server/rest/services/01_Publicacoes_Bases/lim_imovel_sigef_privado_a/FeatureServer/9?f=json) | SICAR por UF, bbox, `cod_imovel`, `status_imovel=AT`. SIGEF por envelope, parcela certificada e registrada. Uso das camadas públicas com atribuição. A consulta autenticada do [SIGEF](https://sigef.incra.gov.br/) fica fora da coleta. Os esquemas não informam titularidade atual nem licença específica de redistribuição. |
| [Receita Federal, leiaute](https://www.gov.br/receitafederal/dados/cnpj-metadados.pdf) e [distribuição oficial](https://arquivos.receitafederal.gov.br/index.php/s/YggdBLfdninEJX9) | Listagem pública WebDAV da competência mensal completa. Empresas por raiz, Estabelecimentos pelo CNPJ inteiro e Sócios pela raiz. A situação é o código da Receita. O leiaute não traz licença própria. O cache bruto contém dados pessoais publicados na origem. Restringir acesso e retenção. |
| [TSE, contas](https://dadosabertos.tse.jus.br/dataset/prestacao-de-contas-eleitorais-2014), [candidatos](https://dadosabertos.tse.jus.br/dataset/candidatos-2014) e [DivulgaCandContas](https://divulgacandcontas.tse.jus.br/divulga/) | Os arquivos vêm do portal de dados abertos, CC BY, com atribuição ao TSE. DivulgaCandContas serve para conferência. Eleições regulares de 2010 em diante, por UF. 2002–2008 não trazem ID individual de receita utilizável nos leiautes examinados. Sem recibo ou ID confiável, a linha fica de fora. O serviço não cruza transferências partidárias ou doadores originários como doação direta. |
| [Câmara, OpenAPI](https://dadosabertos.camara.leg.br/api/v2/api-docs), [termos](https://www2.camara.leg.br/termo-de-uso-e-politica-de-privacidade), [Senado, OpenAPI](https://legis.senado.leg.br/dadosabertos/v3/api-docs) e [política de dados abertos](https://www12.senado.leg.br/dados-abertos) | Uso público com atribuição às Casas. Os esquemas não especificam versão de licença. A Câmara permite busca pelo nome parlamentar. O Senado oferece listas por legislatura. Só há enriquecimento com nome civil e nascimento coincidentes, sem ambiguidade. Divergência de grafia pode impedir a confirmação. Partido da eleição e atual são distintos. Só há data de fim quando informada. Para votações, temas 48 e 51 da Câmara e classificação ambiental ou fundiária do processo no Senado. Votos secretos ficam de fora. |

Uma licença ausente nos metadados permanece pendente de confirmação para redistribuição. O repositório inclui código e testes isolados, sem cópias das bases. Mantenha a atribuição ao publicar resultados e confira as condições de uso de cada origem.

A [Lei das Eleições anotada pelo TSE](https://www.tse.jus.br/legislacao/codigo-eleitoral/lei-das-eleicoes/lei-das-eleicoes-lei-nb0-9.504-de-30-de-setembro-de-1997) registra a ADI 4650 de 17/09/2015. A [Resolução TSE 23.607](https://www.tse.jus.br/legislacao/compilada/res/2019/resolucao-no-23-607-de-17-de-dezembro-de-2019) trata das fontes vedadas. **2014 é a última eleição para doação direta de PJ**. Até lá o campo de origem deve indicar recursos de pessoas jurídicas e o CNPJ completo deve coincidir. A confiança `confirmado_na_fonte` refere-se à doação. De 2016 em diante o motor só procura pessoas físicas no fluxo de sócios. O nome completo normalizado e os seis dígitos visíveis do CPF devem coincidir. O vínculo `socio_pf` recebe `indicio` ou `revisao_humana` se houver múltiplas correspondências. A projeção pública omite nomes, documentos e dados pessoais desses doadores. Bens com uma única área explícita em hectares são marcados `declarado_nao_verificado` na consulta eleitoral separada. Não somamos hectares por político.

### Carga e manutenção

Use Python 3.12 com `requirements.txt`. A configuração de `DatabaseManager` em `config/settings.py` seleciona PostgreSQL em produção. Em SQLite, configure `POLITICO_DB` em um volume persistente compartilhado pela API e pela carga. O padrão local é `/tmp/gaia_politico.db`. A tabela antiga de parlamentares sem proveniência é preservada como `parlamentares_legado`. Faça backup antes da primeira migração.

```bash
python -m src.politico_engine --popular-banco
python -m src.politico_engine --analisar
```

Para reproduzir um recorte menor, use um banco local novo. O comando abaixo limita o enriquecimento da Receita às empresas que já tenham titularidade comprovada.

```bash
export POLITICO_DB="$PWD/data/politico-ap.db"
export POLITICO_CACHE="$PWD/data/.politico-cache"
export POLITICO_UFS=AP POLITICO_DETER_DIAS=30 POLITICO_CNPJ_SOMENTE_TITULARES=1
mkdir -p "$POLITICO_CACHE"
python -m src.politico_engine --popular-banco
```

- `POLITICO_UFS` aceita uma lista com vírgulas, por padrão AC, AM, AP, MA, MT, PA, RO, RR e TO. `POLITICO_MUNICIPIO` aplica um filtro textual adicional no Ibama e DETER. Grafias podem variar. Use o mesmo recorte nas próximas execuções. Alterar o recorte pode retirar registros da seleção ativa.
- `POLITICO_DETER_DIAS` começa em 90 dias. A sincronização revisita os últimos 14 dias além do intervalo desde a última execução. No primeiro dia do mês revê a janela configurada. Registros mais antigos permanecem no banco. `POLITICO_PRODES_ANO` habilita a importação estadual do ano indicado, separada dos alertas. `POLITICO_VOTOS_DIAS` começa em 30 dias. `POLITICO_ELEICOES` e `POLITICO_TSE_UFS` restringem os arquivos eleitorais por listas separadas por vírgulas.
- O padrão do CNPJ inclui os embargados PJ para pesquisa cadastral. Só há busca eleitoral com titularidade comprovada. Reserve espaço para dezenas de GB e tempo para varrer os arquivos nacionais. `POLITICO_CACHE` usa `/tmp/.politico-cache` por padrão. Proteja esse volume e remova versões antigas fora das execuções. A leitura dos arquivos é sequencial, com cache por versão. O TSE usa intervalos HTTP para ler o membro da UF. O Ibama reconcilia o catálogo inteiro e reutiliza geometrias sem alteração. O cache geográfico é semanal.
- O processamento exclui pontos, buffers e polígonos inválidos. Exige uma só parcela com interseção de área positiva e cobertura integral do evento por cadastro. A sobreposição aceita é 1. Sem correspondência segura, o evento permanece sem código atribuído. Uma ocorrência pode aparecer nos dois cadastros. Os números de registros, eventos e imóveis são distintos.
- A chave de titularidade combina cadastro, imóvel e CNPJ. O índice opcional `POLITICO_DOCUMENTOS` é um JSONL local de documentos oficiais abertos, previamente conferidos por uma pessoa. Cada linha tem `tipo`, `url` pública HTTPS de órgão permitido, `sha256` dos bytes originais, `consulta` no formato AAAA-MM-DD e `revisado` verdadeiro. Para `proprietario_atual`, inclua `imovel_id` com prefixo `CAR:` ou `SIGEF:`, `natureza` PJ, `cnpj` completo e `data_aquisicao` se documentada. Para PF use somente `natureza` PF e omita dados pessoais. Para `situacao_embargo`, inclua `seq_tad` e `situacao` igual a `ativo` ou `desembargado`. O motor verifica o domínio e o hash a cada leitura. A conferência de conteúdo e a atualização desse índice são humanas. O hash verifica a integridade dos bytes. Nenhuma página genérica, listagem de embargados ou declaração do CAR basta como prova. Sem documento, o campo fica nulo. O índice deve conter apenas a posição vigente. O banco preserva o histórico.
- Execute novamente o comando para retomar a carga inicial na primeira fonte pendente. Em um encerramento abrupto, aguarde a expiração da reserva de três minutos. Cada fonte publica as alterações e o registro de sucesso na mesma transação. O índice nacional da Receita prepara os arquivos em transações separadas antes da publicação. `ON CONFLICT` usa a chave natural. O hash exclui horários de processamento. Ausências só inativam registros do recorte revisado. A última publicação completa permanece disponível com `desatualizado` em caso de falha. Consulte `fontes_sincronizacao` para contagens, versão e erros. A data de consulta de um registro inalterado é a da versão preservada.
- `/api/politico/analisar` e `/api/politico/grafo` consultam a publicação. `rede_id` aceita a chave de evento ou imóvel. O acervo manual legado passa para `/api/politico/documentos` separado do cálculo. A busca de identidade parlamentar e a consulta eleitoral legada são independentes. A demonstração exige `sandbox=true`. O painel principal usa `POL_VINCULOS`, `POL_TOP`, `POL_RESUMO` e `POL_STATUS` em `/api/dashboard/data`. Durante a carga, os blocos de resultados ficam nulos.
- O **indicador analítico** em `src/politico_cadeia.py` atribui até 40 pontos a imóveis embargados distintos, 40 ao valor em escala logarítmica e 20 à atualidade. Cada recibo conta uma vez por candidatura. A ponderação é 1 para PJ, 0,25 para indício de sócio e zero para revisão. É uma convenção descritiva sem calibração de risco.

### Carga nacional da Receita Federal

O índice nacional inclui empresas, matrizes, filiais e quadro societário (QSA) de todas as UFs, mesmo com o banco político vazio. Ele usa o mesmo `POLITICO_DB` ou PostgreSQL da aplicação. Consulta a [distribuição pública do CNPJ](https://arquivos.receitafederal.gov.br/index.php/s/YggdBLfdninEJX9) sem credenciais. O servidor precisa aceitar `PROPFIND` e downloads HTTP por intervalo.

```bash
python -m src.politico_engine --planejar-receita
python -m src.politico_engine --receita-nacional
python -m src.politico_engine --status-receita
```

- **Planejamento.** O primeiro comando consulta o catálogo sem baixar os ZIPs. Mostra a competência completa mais recente, o tamanho total, o maior arquivo e o espaço livre no cache. Use `--competencia AAAA-MM` no planejamento ou na carga para fixar uma publicação. O motor recusa voltar a um mês anterior ao ativo.
- **Armazenamento.** Em dezembro de 2026 os 30 arquivos somavam 7,60 GB. Reserve no cache privado pelo menos o tamanho do maior ZIP (2,36 GB arredondados para cima nessa competência). O carregador remove cada ZIP nacional depois de confirmar a transação. A verificação de espaço do cache não dimensiona o banco. Planeje separadamente dezenas de GB por competência para dados, índices e registros transacionais. As versões anteriores permanecem para auditoria. No SQLite local, a carga habilita o modo WAL para leitura simultânea. Mantenha o banco e seus arquivos auxiliares no mesmo volume local. Monitore o crescimento e prefira PostgreSQL e um processo de longa duração. Evite o sistema de arquivos efêmero de uma requisição HTTP.
- **Retomada.** Repita o comando para a mesma competência. O carregador confere ETags e tamanhos, retoma downloads parciais, lê o CSV em lotes de 10 mil linhas e valida o leiaute e o CRC. Cada arquivo concluído tem URL, data, SHA-256 e contagem em `receita_arquivos`. Uma alteração no catálogo gera outra versão. Se a transferência falhar, o arquivo estiver inválido ou o manifesto mudar durante a leitura, a publicação anterior continua ativa. Consulte `ativa`, `em_carga`, `arquivos_concluidos`, `por_grupo` e `cnpj.erro` no status. As contagens de `em_carga` incluem só os arquivos confirmados.
- **Consulta.** As visões `receita_empresas_atuais` (raiz), `receita_estabelecimentos_atuais` (CNPJ completo) e `receita_socios_atuais` (raiz) expõem exclusivamente a versão publicada com proveniência. O QSA da raiz também atende às filiais. O motor troca a versão ativa junto com a atualização de `proprietarios_pj` e `socios_pj`. Só projeta nessa seleção os CNPJs de interesse para o GAIA. Um cadastro na Receita por si só nunca comprova titularidade, embargo ou doação.
- **Privacidade.** O índice não armazena endereços, contatos, representantes, nomes nem CPFs dos sócios PF. Para comparar com o TSE, guarda uma chave derivada do nome e dos seis dígitos públicos, de acesso restrito. A razão social fica nula para empresário individual (2135), naturezas do grupo 4 e nomes contendo sequências compatíveis com CPF. Essas entradas ficam fora da seleção do motor. Os ZIPs brutos contêm dados pessoais. Limite o acesso ao banco e a `POLITICO_CACHE`, inclusive aos downloads interrompidos.
- **Atualização mensal.** Após a primeira publicação nacional, o job `cnpj` verifica o catálogo e reutiliza a versão inalterada. Novos CNPJs são atendidos localmente entre as atualizações. Para iniciar a carga nacional pelo agendador ou por `--popular-banco` em uma instalação nova, defina `POLITICO_RECEITA_NACIONAL=1`. Sem o índice ativo nem essa variável, o modo anterior continua gravando apenas o recorte de interesse. `POLITICO_UFS` e `POLITICO_CNPJ_SOMENTE_TITULARES` não reduzem a abrangência do índice nacional.

### Agendamento

Configure `GAIA_ADMIN_TOKEN` no serviço e no ambiente administrativo por variável de ambiente ou Secret Manager. Nunca grave o valor em arquivos. As duas rotas administrativas usam exclusivamente esse token. As demais rotas restritas conservam `X-GAIA-API-Key`.

```bash
curl -fsS -X POST -H "Authorization: Bearer $GAIA_ADMIN_TOKEN" "$GAIA_URL/api/politico/sincronizar?fonte=tudo"
curl -fsS -H "Authorization: Bearer $GAIA_ADMIN_TOKEN" "$GAIA_URL/api/politico/sincronizacao/status"
python -m src.politico_engine --scheduler
```

A criação dos jobs exige `GAIA_URL`, `GCP_REGION`, o projeto ativo no gcloud e o token injetado no ambiente. Confira os comandos impressos por `--scheduler` antes de executá-los. O Cloud Scheduler armazena o cabeçalho configurado no job. Restrinja acesso à configuração, evite rastreamento de shell e atualize os jobs ao rotacionar o token. Para Cloud Run, garanta CPU disponível após a resposta HTTP. A execução em `BackgroundTasks` está sujeita ao ciclo de vida da instância. Prefira um job de longa duração para a carga inicial.

A sincronização retorna 202 e `job_id`. Um lock renovável no banco serializa as publicações, inclusive de fontes diferentes com dependências comuns. Uma tentativa simultânea recebe 409. Use retentativas do Scheduler. Em horário de Brasília, `embargos` roda semanalmente, `deter` e `votacoes` diariamente, `cnpj` e `tse_doacoes` mensalmente e `camara` e `senado` semanalmente. As versões dos arquivos e o conjunto de empresas determinam a necessidade de reprocessar. Novas empresas podem disparar a Receita antes da próxima rodada. `tudo` executa a sequência completa. Configure `POLITICO_CRON_<FONTE>`, `POLITICO_TTL_HORAS_<FONTE>` e `POLITICO_FALHAS` (padrão 3) em `config/settings.py` ou pelo ambiente. Fora do GCP, `POLITICO_AGENDADOR=1` ativa o APScheduler no ciclo de vida do FastAPI. Use apenas uma instância agendadora. Por padrão ele fica desligado.
