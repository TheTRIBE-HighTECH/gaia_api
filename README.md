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

O campo `sandbox` identifica simulações. O painel `/dashboard` lista alertas DETER já persistidos, separados por período, e mostra o resultado da última atualização. O painel `/dashboard/demo` e a análise política apresentam dados de demonstração. A análise real de beneficiários depende de uma fonte verificável de vinculação entre imóveis e titulares. A análise de IA em modo real usa alertas DETER já persistidos e informa quais outras camadas estão indisponíveis. A hidrologia calcula métricas da vazão observada quando a fonte responde e sinaliza quando falta uma série de desmatamento da bacia. Classificações heurísticas e cruzamentos geográficos aproximados servem à triagem.

Bancos auxiliares e caches de integrações com caminho em `/tmp` são locais à instância do Cloud Run. Para reter registros de ancoragem entre reinicializações, configure `CUSTODY_DB` em um volume persistente que suporte SQLite.

### Classificar eventos da Amazônia com Prithvi

A rota protegida `GET /api/ml/analisar/prithvi/classificar` usa um adaptador LoRA treinado com Sentinel-2 de 2023 e referências PRODES, DETER e Censipam. Em 2024, acertou **100 de 115 eventos** de teste. A classificação exige um evento já mapeado e escolhe entre desmatamento, degradação e garimpo. Não há classe de floresta sem alteração. Apenas dez casos de garimpo entraram no teste.

Veja [as métricas por classe, os limites, a reprodução do treino e a chamada da API](docs/prithvi/treino.md). O adaptador acompanha o código. Instale o modelo base e as dependências de ML antes de consultar a rota.

### Comparar cenas com Prithvi

A rota protegida `GET /api/ml/analisar/prithvi` compara duas cenas Sentinel-2 L2A do Planetary Computer. O comando `python -m src.ml_engine --baixar-modelo` instala os pesos oficiais verificados em `GAIA_MODELS`. A comparação produz uma grade de diferenças para revisão, sem atribuir classes ou gerar alertas. Consulte [a instalação, os exemplos e os dez resultados na Amazônia](docs/prithvi/README.md).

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
