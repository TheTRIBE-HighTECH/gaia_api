# Prithvi na Amazônia

Esta página descreve a comparação de duas datas. Para a classificação supervisionada com uma cena em um ponto já mapeado, consulte o [treino regional e a avaliação por classe](treino.md).

Em 28/12/2026 o GAIA comparou 20 cenas Sentinel-2 L2A em dez pontos, com duas datas por ponto. **Apuí e Altamira apresentaram as maiores distâncias medianas** entre as representações produzidas pelo modelo. As medidas descrevem janelas de aproximadamente 4,8 km de lado ao redor das coordenadas de coleta. Elas não representam o município inteiro.

![Grades das dez comparações com escala comum e máscara de dados insuficientes](comparacao.svg)

[Resultados numéricos por célula, coordenadas e proveniência em JSON](distancias.json)

## Como interpretar

Os links nas datas abrem os registros originais das cenas no Microsoft Planetary Computer. Das 1.000 células, 750 tinham pelo menos 90% dos pixels válidos simultaneamente nas duas datas. O percentil 90 indica o valor abaixo do qual ficaram cerca de 90% das distâncias válidas no recorte. Uma distância maior indica maior diferença nas características da imagem.

| Local de referência | Cena anterior | Cena atual | Células válidas | Mediana | Percentil 90 |
|---|---|---|---:|---:|---:|
| Apuí (AM) | [2025-07-20](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20250720T142101_R010_T20MRT_20250720T173918) | [2026-11-24](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2A_MSIL2A_20261124T142041_R010_T20MRT_20261124T184702) | 100/100 | 0,0817 | 0,0886 |
| Altamira (PA) | [2025-08-12](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2A_MSIL2A_20250812T135131_R024_T22MCB_20250812T184613) | [2026-11-03](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20261103T134701_R024_T22MCB_20261103T170607) | 67/100 | 0,0467 | 0,0834 |
| Humaitá (AM) | [2025-08-12](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20250812T142731_R053_T20MMS_20250812T193013) | [2026-11-10](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2B_MSIL2A_20261110T142719_R053_T20MMS_20261110T164712) | 90/100 | 0,0368 | 0,0666 |
| Itaituba (PA) | [2025-07-17](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20250717T141111_R110_T21MWR_20250717T171113) | [2026-12-09](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20261209T140751_R110_T21MWR_20261209T173003) | 61/100 | 0,0295 | 0,0710 |
| Cruzeiro do Sul (AC) | [2025-08-29](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2B_MSIL2A_20250829T150719_R082_T18MYS_20250829T184452) | [2026-11-29](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2A_MSIL2A_20261129T150931_R082_T18MYS_20261129T210908) | 41/100 | 0,0257 | 0,0489 |
| Rio Branco (AC) | [2025-09-12](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2B_MSIL2A_20250912T144729_R139_T19LFK_20250912T182216) | [2026-12-11](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20261211T144731_R139_T19LFJ_20261211T180320) | 72/100 | 0,0254 | 0,0404 |
| Caracaraí (RR) | [2025-09-21](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20250921T142731_R053_T20NQH_20250921T193415) | [2026-11-25](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20261125T142751_R053_T20NQH_20261125T174608) | 43/100 | 0,0251 | 0,0522 |
| Tefé (AM) | [2025-08-30](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2B_MSIL2A_20250830T143749_R096_T20MLB_20250830T181808) | [2026-11-08](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20261108T143741_R096_T20MLB_20261108T175553) | 100/100 | 0,0181 | 0,0324 |
| Porto Velho (RO) | [2025-08-27](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2B_MSIL2A_20250827T142719_R053_T20LMQ_20250827T163048) | [2026-11-10](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2B_MSIL2A_20261110T142719_R053_T20LMQ_20261110T180922) | 97/100 | 0,0151 | 0,0367 |
| Manaus (AM) | [2025-08-24](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2A_MSIL2A_20250824T142811_R053_T20MRC_20250824T192213) | [2026-11-25](https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/S2C_MSIL2A_20261125T142751_R053_T20MRC_20261125T174608) | 79/100 | 0,0135 | 0,0185 |

**Limitações.** Os pares comparam meses e condições atmosféricas diferentes. Nuvens residuais, névoa, cheias, sazonalidade agrícola e iluminação podem afetar a medida. A cobertura também varia entre recortes. A distância não mede hectares nem representa probabilidade de desmatamento. Para investigar uma mudança, compare cenas da mesma época do ano, verifique a máscara e confronte com séries temporais, DETER e PRODES.

## Reproduzir

Em Python 3.12, instale as dependências de satélite e a versão do PyTorch adequada ao equipamento. O perfil completo `requirements-ml.txt` também atende. Para uma instalação CPU Linux com o PyTorch usado no teste, execute os comandos abaixo na raiz do repositório.

```bash
python -m pip install -r requirements-satellite.txt
python -m pip install torch==2.8.0 --index-url https://download.pytorch.org/whl/cpu
export GAIA_MODELS="$PWD/data/modelos"
python -m src.ml_engine --baixar-modelo
python -m src.ml_engine --prithvi --lat -3.33 --lon -52.28 \
  --anterior S2A_MSIL2A_20250812T135131_R024_T22MCB_20250812T184613 \
  --atual S2C_MSIL2A_20261103T134701_R024_T22MCB_20261103T170607
```

O exemplo usa Altamira. Substitua o centro e os IDs pelos campos `latitude`, `longitude` e `fontes[].cena` do JSON. Instale os pesos em volume persistente acessível pelo usuário do serviço. Mantenha o mesmo `GAIA_MODELS` na API. Sem configuração, o diretório local é `/tmp/gaia_models`. O arquivo oficial requer 453.671.052 bytes e tem o SHA-256 conferido no download e antes do primeiro carregamento. A instalação é explícita e dispensa credenciais do Hugging Face.

### API

`GET /api/ml/status` informa se o arquivo está presente. A validação dos pesos ocorre ao carregar o modelo. A comparação usa a mesma autenticação do restante de `/api/ml/analisar`. Em ambientes protegidos, configure a chave do serviço no ambiente do cliente.

```bash
curl -fsSG "$GAIA_URL/api/ml/analisar/prithvi" \
  -H "X-GAIA-API-Key: $GAIA_API_KEY" \
  --data-urlencode 'lat=-3.33' --data-urlencode 'lon=-52.28' \
  --data-urlencode 'anterior=S2A_MSIL2A_20250812T135131_R024_T22MCB_20250812T184613' \
  --data-urlencode 'atual=S2C_MSIL2A_20261103T134701_R024_T22MCB_20261103T170607'
```

Cada consulta lê metadados e até 14 recortes de bandas remotas. Preveja tempo de rede e memória por processo. A rota exige dois IDs de cenas públicas em ordem cronológica. Retorna HTTP 422 para pares inválidos ou cobertura insuficiente e 503 para indisponibilidade do modelo ou da fonte. Não executa simulação, não substitui o modelo por limiares e não grava alertas. A rota original de segmentação continua independente.

## Método e verificações

1. Para a série acima, foram conferidos os hashes das coletas Sentinel-2 do GAIA. A banda B8A foi obtida nos mesmos itens STAC em substituição à B08. A rota pública relê todas as bandas e a classificação SCL diretamente do [Planetary Computer](https://planetarycomputer.microsoft.com/dataset/sentinel-2-l2a). O teste da API em Altamira e Caracaraí e o teste da linha de comando em Apuí reproduziram as três grades completas.
2. Os dados usam B02, B03, B04, B8A, B11 e B12, em reflectância multiplicada por 10.000. O deslocamento de 1.000 unidades é descontado para a versão de processamento Sentinel-2 a partir de 04.00. A máscara conserva as classes SCL 2, 4, 5 e 6 e exclui dados ausentes. Os mesmos pixels são utilizados em ambas as datas.
3. Uma janela central de 480 × 480 pixels é reduzida por médias de 3 × 3 para 160 × 160, cerca de 30 m por pixel. Cada célula da grade final corresponde a 16 × 16 desses pixels. Onde o bloco 3 × 3 não contém amostras, o valor de entrada após normalização é zero. As células com cobertura comum inferior a 90% ficam fora da atenção do modelo e recebem `null`. A grade começa no noroeste. A caixa geográfica segue oeste, sul, leste e norte em EPSG:4326.
4. O [Prithvi-EO-1.0-100M da IBM e NASA](https://huggingface.co/ibm-nasa-geospatial/Prithvi-EO-1.0-100M/tree/f3a9ea7a1723621b0aeceb4de993093704d712c5) usa licença Apache 2.0. A normalização segue a configuração publicada. O encoder processa cada data separadamente com T=1. A medida por célula é 1 menos a similaridade de cosseno entre os dois vetores de 768 componentes. A escala teórica é de 0 a 2. As cores são faixas de visualização, sem limiares de decisão.
5. A representação base foi pré-treinada em HLS L30 nos Estados Unidos. Aqui usamos Sentinel-2 L2A reamostrado, sem harmonização HLS completa nem treinamento supervisionado local. O teste de paridade comparou vetores com `PrithviViT.forward_features` da revisão fixada, na CPU, sem descartar células. O erro absoluto máximo observado no par de Porto Velho foi 0,00000143. Para repetir o teste offline de regressão numérica com os pesos instalados, use `python -m pytest -q tests/test_prithvi.py`.
