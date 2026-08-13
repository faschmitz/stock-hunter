# stock-hunter

Screener diário de **microcaps e small caps de tecnologia listadas nos EUA**, com foco em
**IA** e **computação quântica**. Combina três pilares de sinal:

| Pilar | Peso padrão | O que mede |
|---|---|---|
| **Quant** | 0.40 | Momentum multi-horizonte, força relativa vs IWM/QQQ, anomalia de volume, RSI, proximidade da máxima de 52 semanas |
| **Fundamental** | 0.30 | *Runway* de caixa, diluição, crescimento de receita, margem bruta, dívida, compras de insiders |
| **Hype** | 0.30 | Menções no Reddit, StockTwits, volume de notícias, Google Trends, short interest |

Saídas: ranking diário persistido em SQLite, dashboard Streamlit local e publicação
automática dos *top picks* no X.com.

---

## Instalação

```bash
# 1. uv (gerenciador de pacotes)
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. dependências
cd /mnt/c/Projects/stock-hunter
uv sync

# 3. banco
uv run stock-hunter init-db
```

**Nenhuma chave de API é necessária para rodar o núcleo do sistema.** Universo, preços e
fundamentos vêm de fontes gratuitas. As chaves são opcionais e adicionam pilares.

### Fontes de dados

| Fonte | Para quê | Chave? | Custo |
|---|---|---|---|
| **Yahoo Finance** (yfinance) | Universo (screener), perfis/descrições, preços EOD ajustados | Não | Grátis |
| [SEC EDGAR](https://www.sec.gov/edgar) | Caixa, burn, receita, diluição, eventos 8-K/S-1/424B5 | Não (só `SEC_USER_AGENT` com e-mail) | Grátis |
| [FINRA](https://api.finra.org) | Short interest / *days-to-cover* (~23 mil símbolos) | Não | Grátis |
| [Reddit](https://www.reddit.com/prefs/apps) (app tipo *script*) | Menções e sentimento — motor do pilar de hype | Sim | Grátis |
| [X / Twitter](https://developer.x.com) | Publicação dos picks | Sim | Free tier (~500 posts/mês) |
| Google Trends (pytrends) | Interesse de busca | Não | Grátis, API não-oficial e frágil |
| StockTwits | Volume de mensagens, ratio bull/bear | Não | **Atrás de Cloudflare hoje** |
| [Financial Modeling Prep](https://site.financialmodelingprep.com/) | Alternativa paga ao Yahoo + notícias e insiders | Sim, **paga** | Ver abaixo |

Cada coletor que falha é registrado na tabela `runs`, sua métrica some e o peso
redistribui entre as demais. Cada ticker registra em `pillars_present` quais pilares
realmente contribuíram, para você nunca comparar um score de 3 pilares com um de 2 sem saber.

### Sobre a Financial Modeling Prep

O sistema tem um coletor FMP completo, selecionável com `provider: fmp` no `config.yaml`.
Mas **o plano gratuito não serve para este projeto** — verificado empiricamente:

```
historical-price-eod/light   AAPL 200 (1255 barras)   IONQ 402   RGTI 402   QBTS 402
```

O free tier libera uma **lista branca de large caps**. AAPL, MSFT e NVDA retornam cinco
anos de histórico; toda micro e small cap retorna HTTP 402. É exatamente o inverso do que
um caçador de microcaps precisa.

Planos pagos (preços anuais, agosto/2026): Starter **US$19/mês**, Premium **US$49/mês**.
Se um dia quiser assinar, o **Starter basta** — ele traz preços históricos, perfis e
notícias. A limitação de "fundamentos apenas anuais" do Starter **não importa aqui**,
porque a SEC EDGAR já entrega os trimestrais de graça e com melhor qualidade para
microcaps. Premium só acrescenta dados que este sistema não usa.

> Rode `uv run stock-hunter check-provider` a qualquer momento para ver exatamente o que
> a sua configuração alcança.

O código se protege de um erro silencioso perigoso: se um plano devolver demonstrativos
**anuais** quando pedimos trimestrais, `looks_quarterly()` detecta pelo espaçamento das
datas e passa a bola para a EDGAR. Sem essa checagem, quatro anos seriam tratados como
quatro trimestres e o *cash runway* sairia ~4x maior — sem erro nenhum aparecer.

---

## Uso

```bash
uv run stock-hunter universe --refresh    # monta/atualiza o universo (~300-900 tickers)
uv run stock-hunter backfill --days 400   # histórico inicial de preços
uv run stock-hunter scan                  # roda o pipeline e imprime o top 20
uv run stock-hunter dashboard             # abre o dashboard Streamlit
uv run stock-hunter post --dry-run        # mostra o tweet sem publicar
uv run stock-hunter health                # o que funcionou e o que falhou nos últimos scans
uv run stock-hunter check-provider        # o que a sua chave FMP alcança
```

Flags úteis:

| Flag | Para quê |
|---|---|
| `scan --offline` | Re-scora o que já está no banco **sem nenhuma chamada de API**. É assim que você ajusta pesos no `config.yaml` e vê o efeito na hora, de graça. |
| `scan --skip-hype` | Só quant + fundamentos. |
| `scan --limit 50` | Amostra rápida para testar. |
| `post --force` | Publica de novo uma data já publicada. |

---

## Onde ficam os dados

O código vive em `/mnt/c`, mas o **banco fica no filesystem Linux** (`~/.local/share/stock-hunter/`).
Isso é intencional: o modo WAL do SQLite não funciona de forma confiável em `/mnt/c` (drvfs/9p).
Ajuste `data_dir` em `config/config.yaml` se quiser outro lugar.

```
~/.local/share/stock-hunter/
├── stockhunter.db     # tickers, prices, fundamentals, hype_daily, scores, events, posts, runs
├── cache/             # respostas de API em disco, com TTL por fonte
└── logs/
```

---

## Configuração

Tudo que é ajustável está em `config/config.yaml`: faixa de market cap, exchanges, palavras-chave
dos temas, filtros duros (preço mínimo, liquidez), **pesos de cada pilar e de cada sub-métrica**,
e o tamanho do funil de coleta. Nenhum número mágico no código.

Ciclo de ajuste sem gastar API: edite os pesos e rode `stock-hunter scan --offline`.

### Como o score é montado

Cada métrica é *winsorizada* (p2/p98) e convertida em z-score **dentro do universo do dia**,
depois combinada por pesos e virada em percentil 0–100. Três decisões que valem conhecer:

- **Pré-receita não é penalizado.** Abaixo de US$1M de receita TTM, crescimento e margem
  ficam neutros e o peso migra para *runway* e diluição — que é o que decide se uma
  quântica pré-receita sobrevive.
- **Dívida sobre ativos, não sobre patrimônio.** Microcap frequentemente tem patrimônio
  negativo, o que torna D/E inútil ou de sinal invertido.
- **Força relativa é alfa ajustado por beta**, não retorno menos benchmark. Subtrair a
  mesma constante de todos não muda nada num ranking cross-sectional; beta varia por
  ticker e separa quem subiu sozinho de quem só pegou carona na alta das small caps.

O pilar de hype mede **aceleração**, não nível: menções de hoje contra a própria linha de
base de 30 dias do ticker, com piso de sigma de Poisson (√média) para que um papel
naturalmente movimentado não marque 2-sigma a cada oscilação.

### Classificação de temas: núcleo vs exposição

O tema vem da **descrição do negócio**, nunca do nome da empresa. Nomes mentem:
"Quantum Corporation" fabrica fitas de armazenamento, "Quantum Leap Acquisition Corp" é
uma SPAC vazia e "QTREX Quantum Ltd." vende equipamento de suporte à vida. Descrições não
mentem do mesmo jeito, e IonQ, Rigetti e D-Wave descrevem sua tecnologia real ali.

Duas salvaguardas a mais, ambas encontradas rodando contra o mercado de verdade:

**SPACs são descartados.** Uma empresa de aquisição sem operação descreve os setores que
*pretende* comprar — o que, para um classificador de palavras-chave, lê exatamente como
uma empresa quântica real. Filtro por `industry: Shell Companies` e por frases como
"does not have significant operations".

**Núcleo e exposição são separados.** Uma foundry que "*serve* computação quântica,
aeroespacial e automotivo" tem exposição genuína, mas não é uma empresa quântica.
O discriminador é objetivo e foi calibrado contra pontos de referência conhecidos:

| | frases fortes distintas na descrição |
|---|---|
| Puras (IonQ, Rigetti, D-Wave, Horizon Quantum, BTQ) | **2 a 3** |
| Periféricas (SkyWater, Aeluma, ZenaTech) | **exatamente 1** |

Quem *é* do tema menciona qubits, processadores e algoritmos quânticos. Quem apenas
fornece menciona "quantum computing" uma vez, numa lista de mercados. As periféricas
continuam no universo — exposição real interessa — mas aparecem marcadas com `*` no
dashboard, com um filtro "Only core plays" para escondê-las.

---

## Automação diária

`scripts/run_daily.sh` roda `scan` e depois `post`, é idempotente (rodar duas vezes no mesmo
dia faz upsert, não duplica) e grava log em `~/.local/share/stock-hunter/logs/`.

**Opção A — cron dentro do WSL** (já ativo nesta máquina):

```cron
30 19 * * 1-5 /mnt/c/Projects/stock-hunter/scripts/run_daily.sh >> ~/.local/share/stock-hunter/logs/cron.log 2>&1
```

19:30 (horário de Brasília) é seguro o ano todo — o fechamento em Nova York cai às 17:00 ou
18:00 BRT dependendo do horário de verão americano.

**Opção B — Windows Task Scheduler** (mais confiável): o cron do WSL só dispara com a distro
de pé. Agende uma tarefa diária chamando:

```
wsl.exe -d <sua-distro> -e /mnt/c/Projects/stock-hunter/scripts/run_daily.sh
```

---

## Desenvolvimento

```bash
uv run pytest       # 72 testes, nenhum toca a rede
uv run ruff check src/ tests/
```

Os testes cobrem normalização, os três pilares, filtros duros, o pipeline ponta a ponta
(com banco temporário), extração de tickers do Reddit, classificação de temas, o
publicador e a renderização das quatro páginas do dashboard.

## Limitações conhecidas

- **Backtest só vale a partir do dia em que a coleta começa.** Não há histórico
  retroativo de empresas deslistadas neste orçamento. Tickers que saem do universo são
  marcados `is_active = 0` e nunca apagados, para o histórico não ficar enviesado.
- **StockTwits está bloqueado** por proteção anti-bot; o sistema segue sem ele.
- **Short interest da FINRA é lento** (quinzenal, ~8 dias após a liquidação): serve como
  bônus de squeeze, não como gatilho de timing.
- **Hype é reflexivo.** Quando o WSB explode, boa parte do movimento já passou. Por isso
  o pilar é capado em 0.30 e a página *Movers* enfatiza aceleração, não nível.

## Aviso

Isto é uma ferramenta de *screening* automatizado, não recomendação de investimento.
Microcaps são ilíquidas, voláteis e frequentemente pré-receita — os scores são um ponto de
partida para pesquisa, não um sinal de compra.
