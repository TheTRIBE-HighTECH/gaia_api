# Classificação de eventos na Amazônia com Prithvi

O GAIA acertou **100 de 115 eventos de 2024** depois de ajustar o Prithvi com 131 eventos de 2023. A acurácia observada foi **87,0%** e o F1 macro foi **84,4%**. As referências são mapas de monitoramento ambiental. Esta validação retrospectiva mede concordância com os mapas em pontos selecionados, sem verificação de campo.

**Use apenas para revisar uma alteração já mapeada.** O modelo sempre escolhe uma de três classes. Sem uma classe de áreas inalteradas, ele pode classificar uma floresta intacta como alteração. Não use para procurar novos alertas, medir hectares, confirmar atividade em curso ou determinar legalidade.

[Adaptador treinado](../../src/prithvi_amazonia.npz) · [Manifesto de recortes](amostras.json) · [Métricas e previsões por evento](metricas.json) · [Código de treino](../../src/train_prithvi.py)

## Resultado em dados reservados

A precisão indica quantas previsões de cada classe coincidiram com o mapa. A revocação indica quantos eventos do mapa foram reconhecidos. O F1 combina as duas medidas pela média harmônica.

| Classe | Acertos / previsões | Precisão e IC de 95% | Acertos / referências | Revocação e IC de 95% | F1 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Desmatamento | 47 / 53 | 88,7% (77,4–94,7%) | 47 / 54 | 87,0% (75,6–93,6%) | 87,9% |
| Degradação | 46 / 54 | 85,2% (73,4–92,3%) | 46 / 51 | 90,2% (79,0–95,7%) | 87,6% |
| Garimpo | 7 / 8 | 87,5% (52,9–97,8%) | 7 / 10 | 70,0% (39,7–89,2%) | 77,8% |

Os intervalos de Wilson são descritivos e assumem observações independentes. A concentração regional, o compartilhamento de cenas dentro de cada conjunto e a seleção de exemplos com boa visibilidade limitam essa hipótese. As diferentes janelas de coleta também podem associar a estação do ano ao rótulo. A frequência das classes na amostra afeta a precisão. Não se deve extrapolar os percentuais para toda a Amazônia.

### Onde o modelo errou

As linhas indicam a referência e as colunas indicam a previsão.

| Referência | Desmatamento | Degradação | Garimpo |
| --- | ---: | ---: | ---: |
| Desmatamento | **47** | 6 | 1 |
| Degradação | 5 | **46** | 0 |
| Garimpo | 1 | 2 | **7** |

Dos 15 erros, 11 foram trocas entre desmatamento e degradação. O modelo deixou de reconhecer três dos dez garimpos e atribuiu garimpo a um desmatamento. A referência de garimpo é particularmente pequena em relação à célula de análise. No teste, a interseção DETER/Censipam cobriu uma fração mediana de apenas 4,5% da célula central, contra 98,0% em desmatamento e 100% em degradação. Essas frações são razões geométricas locais em EPSG:4326. O classificador aprende o contexto do ponto e pode responder ao entorno.

### Separação temporal e espacial

- O treino usou 57 desmatamentos, 57 degradações e 17 garimpos de 2023, distribuídos em 78 quadrículas MGRS. A validação cruzada agrupou por quadrícula em quatro partições estratificadas, com semente 17. Entre 4, 8, 12, 20 e 30 épocas, o melhor F1 macro combinado das previsões fora da partição de ajuste foi 89,1% em 20 épocas. Essa medida serviu para escolher a duração do treino.
- O ajuste final usou todo o treino de 2023. O programa gravou e reabriu os pesos antes de processar o teste de 2024. Nenhuma cena STAC é comum aos dois conjuntos. A distância mínima entre centros de treino e teste foi 16,27 km, calculada por Haversine.
- Em 2024, 30 das 75 quadrículas também apareceram em 2023. Em uma análise adicional, mantendo os pesos fixos e excluindo as quadrículas comuns, sobraram 62 eventos em 45 quadrículas. Foram **52 acertos, 83,9% de acurácia e 83,8% de F1 macro**. Esse subconjunto contém seis garimpos e faz parte do teste principal.
- A avaliação é retrospectiva. Os produtos podem ter sido publicados ou revisados após a data da imagem. As cenas de 2025 e 2026 da [comparação entre datas](README.md) não participaram deste experimento.

## De onde vieram os rótulos

Coleta inicial em 28/12/2026. O [verificador das referências](../../src/prithvi_referencias.py) contém as oito consultas WFS 2.0.0, os filtros e os testes de geometria. Use ano, camada e identificador juntos para localizar o registro original. A data da referência corresponde à imagem ou à observação indicada pelo órgão. O dia exato do início da alteração pode ser anterior.

| Rótulo | Referência e regra |
| --- | --- |
| Desmatamento | [PRODES Amazônia, TerraBrasilis/INPE](https://terrabrasilis.dpi.inpe.br/geoserver/ows?service=WFS&request=GetCapabilities), camada `prodes-amazon-nb:yearly_deforestation_biome`, classe `DESMATAMENTO`, `def_cloud=0`, `area_km>0.35` e `image_date` de maio a agosto do ano. |
| Degradação | [DETER Amazônia, INPE](https://terrabrasilis.dpi.inpe.br/geoserver/ows?service=WFS&request=GetCapabilities), camada `deter-amz:deter_amz`, `classname='DEGRADACAO'`, `areamunkm>0.35` e `view_date` de maio a agosto. |
| Garimpo | DETER `MINERACAO` de março a setembro com interseção no mesmo ano com o [Painel do Garimpo do Censipam](https://panorama.sipam.gov.br/geoserver/ows?service=WFS&request=GetCapabilities), camada `painel_do_garimpo:tb_alerta_garimpo`. O ponto deve estar dentro de ambos. Exige `area_ha>=1`, `id_st_validacao=1`, `id_st_revisao=1` e datas de validação e revisão preenchidas no Censipam. |

O PRODES fornece o rótulo de desmatamento. Degradação e garimpo exigem referências complementares. O cruzamento de garimpo é uma aproximação documental e não garante que os órgãos tenham observado o mesmo evento. A razão entre a área de interseção e a área do menor polígono, em coordenadas da fonte, deve ser de pelo menos 25%. Foi escolhida a maior razão elegível por polígono DETER. Para as outras classes, foram descartadas interseções com as demais camadas consultadas naquele ano. A consulta ao Censipam de 2023 já filtrava os dois códigos de situação. Em 2024 esse filtro foi aplicado localmente à seleção de garimpo.

### Escolha de pontos e imagens

1. Consideramos geometrias válidas em AC, AM, AP, MT, PA, RO e RR. Usamos um ponto interno próximo do centro do maior círculo inscrito na maior componente do polígono ou da interseção, com `polylabel` e tolerância de 0,00012°. A seleção por ano utilizou embaralhamento com semente 17 e separação mínima inicial de 0,045° entre pontos. A amostra é dirigida e favorece alterações extensas nas duas primeiras classes.
2. Para cada centro, a busca no [Sentinel-2 L2A do Planetary Computer](https://planetarycomputer.microsoft.com/dataset/sentinel-2-l2a) considerou até 60 resultados nos 90 dias a partir da referência do INPE, limitados ao ano. Entre cenas que cobriam o recorte, foram tentadas até quatro em ordem de cobertura de nuvens. Dos 324 centros consultados, 314 forneceram um recorte utilizável. O manifesto fixa a cena e o SHA-256 do recorte, evitando uma nova seleção conforme o catálogo mude.
3. Em garimpo, exigimos também que a cena fosse de **0 a 90 dias após a imagem do Censipam**. Foram excluídos 54 casos, dos quais 12 tinham referência Censipam posterior à cena e 42 excediam 90 dias. O manifesto contém 260 amostras. Dos 129 pontos de 2024, 14 ficaram a menos de 15 km de algum centro de treino e foram retirados do teste. Não há repetição de polígono, ID do Censipam ou hash de recorte no manifesto.
4. Cada recorte tem 80 × 80 pixels, aproximadamente 2,4 km de lado, com reamostragem pelo vizinho mais próximo. As bandas são B02, B03, B04, B8A, B11 e B12. O SCL serve somente para a máscara. Exigimos SCL 2, 4, 5 ou 6 e sinal válido nas seis bandas em ao menos 70% do recorte, 90% da célula central de 16 × 16 pixels e nos quatro pixels centrais. O hash é calculado sobre as sete bandas nessa ordem em uint16 little-endian, antes da calibração.
5. Para a versão de processamento 04.00 em diante, subtraímos 1.000 dos valores digitais e truncamos valores negativos em zero. Usamos a normalização da revisão fixa do [Prithvi-EO-1.0-100M da IBM e NASA](https://huggingface.co/ibm-nasa-geospatial/Prithvi-EO-1.0-100M/tree/f3a9ea7a1723621b0aeceb4de993093704d712c5), sob Apache 2.0. Pixels inválidos recebem zero após normalização. Células com cobertura inferior a 70% ficam fora da atenção. O pré-treino original utilizou HLS L30. Os recortes Sentinel-2 reamostrados não passaram pela harmonização HLS completa.

## Ajuste e reprodução

O ajuste supervisionado usa LoRA de posto 4 na última projeção `blocks.11.mlp.fc2` e um classificador linear de três saídas. Os pesos originais ficam congelados. Os 17.667 parâmetros treináveis recebem apenas características da imagem. Os nomes das fontes, identificadores, datas e coordenadas não entram no classificador. A rede considera o token central de aproximadamente 480 m com contexto do restante do recorte. Calculamos a média dos escores em quatro orientações (0°, 90°, 180° e 270°) antes da função de perda, contando cada evento uma vez.

Usamos AdamW, lotes de 16, taxas de 0,001 no adaptador e 0,003 no classificador, decaimento de 0,01, limite de norma de gradiente de 1 e entropia cruzada ponderada pelo inverso da frequência das classes. A repetição em CPU produziu o mesmo SHA-256 do adaptador e as mesmas 115 previsões. O teste automatizado confere as métricas contra o scikit-learn. Diferentes versões, plataformas e bibliotecas numéricas podem produzir diferenças.

Na raiz do repositório, com Python 3.12 em ambiente virtual, execute os comandos abaixo. As versões usadas foram Python 3.12.14, PyTorch 2.8.0 CPU, NumPy 2.3.5, scikit-learn 1.8.0, Rasterio 1.5.2 e Shapely 2.2.0.

```bash
python -m pip install -r requirements-satellite.txt \
  numpy==2.3.5 scikit-learn==1.8.0 rasterio==1.5.2 shapely==2.2.0
python -m pip install torch==2.8.0 --index-url https://download.pytorch.org/whl/cpu
export GAIA_MODELS="$PWD/data/modelos"
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1
python -m src.ml_engine --baixar-modelo
python -m src.prithvi_referencias
python -m src.train_prithvi
sha256sum src/prithvi_amazonia.npz data/treino-prithvi/prithvi_amazonia.npz
```

O verificador consulta os dois serviços WFS e armazena somente os campos necessários em `data/referencias-prithvi`. O treino usa o manifesto fixo e baixa os recortes para `data/recortes-prithvi`. Os dois comandos aceitam `--offline` com o respectivo cache preenchido. Uma resposta incompleta, uma referência divergente ou um hash incompatível interrompe a etapa correspondente. Se o catálogo mudar, investigue a diferença antes de atualizar o manifesto. Os caches e os 453.671.052 bytes dos pesos base ficam fora do Git.

O treino grava o adaptador e `metricas.json` em `data/treino-prithvi`. Ele mantém o modelo servido pela API intacto. A API só aceita o SHA-256 do adaptador avaliado, `07ef6486238353bb59f5c3880b2ac26cbae8532828411a9936a730d5ad7941aa`. Uma nova versão requer revisar os resultados e atualizar o arquivo e seu hash juntos.

## Consultar a API

Mantenha `GAIA_MODELS` disponível para o servidor e instale as dependências acima. Com o serviço [em execução](../../README.md#rodar-localmente), indique o centro do evento, a cena e a confirmação de que a alteração foi previamente mapeada.

```bash
curl -fsSG "${GAIA_URL:-http://localhost:8080}/api/ml/analisar/prithvi/classificar" \
  -H "X-GAIA-API-Key: $GAIA_API_KEY" \
  --data-urlencode 'evento_mapeado=true' \
  --data-urlencode 'lat=-6.203596' --data-urlencode 'lon=-57.4119978' \
  --data-urlencode 'cena=S2A_MSIL2A_20240403T140701_R110_T21MVP_20240403T194240'
```

O exemplo de teste `deter_amz.143929_hist` retornou `garimpo`, de acordo com a referência. Já `deter_amz.143906_hist` retornou `degradacao` apesar da referência de garimpo. Ambos constam no arquivo de previsões.

A resposta inclui classe, cena, data, URL STAC, centro na ordem longitude/latitude, cobertura válida central e hashes dos pesos e do recorte. A cobertura mede visibilidade e não expressa confiança na classificação. O parâmetro `evento_mapeado` é uma declaração do chamador. A rota limita as coordenadas a um retângulo regional e não verifica se há um polígono oficial no ponto. Não há simulação, escrita de alertas ou probabilidade calibrada. Parâmetros inválidos ou cobertura insuficiente retornam HTTP 422. Falta de pesos ou indisponibilidade da fonte retorna 503.

### Verificar as 115 chamadas

Na validação com FastAPI local e o Planetary Computer ao vivo, os **115 recortes** tiveram SHA-256 igual ao do manifesto e as 115 respostas reproduziram as previsões, inclusive os 15 erros. Isso testa a execução do modelo servido, sem aumentar o tamanho da amostra. Os oito arquivos de referências também foram verificados novamente por WFS e em cache.

Para repetir a verificação, use a API local em CPU, com o mesmo modelo e acesso à rede. O trecho abaixo interrompe a verificação se faltar um evento, se o serviço falhar ou se houver diferença em uma previsão ou em um recorte.

```bash
python - <<'PY'
import json, os
import requests
from src.train_prithvi import MANIFEST, split

url = os.getenv("GAIA_URL", "http://localhost:8080").rstrip("/")
headers = {"X-GAIA-API-Key": os.getenv("GAIA_API_KEY", "")}
_, teste = split(json.loads(MANIFEST.read_text()))
relatorio = json.loads(MANIFEST.with_name("metricas.json").read_text())
acertos = 0
for ponto, resultado in zip(teste, relatorio["predicoes"], strict=True):
    parametros = {k: ponto[k] for k in ("cena", "lat", "lon")}
    resposta = requests.get(
        url + "/api/ml/analisar/prithvi/classificar", headers=headers,
        params={**parametros, "evento_mapeado": "true"}, timeout=130,
    )
    resposta.raise_for_status()
    dados = resposta.json()
    if (ponto["id"] != resultado["id"] or dados["sha256_recorte"] != ponto["sha256"]
            or dados["classe"] != resultado["predicao"]
            or dados["sha256_adaptador"] != relatorio["sha256_adaptador"]):
        raise ValueError(ponto["id"])
    acertos += dados["classe"] == ponto["classe"]
print(acertos, "acertos em", len(teste), "eventos")
PY
```
