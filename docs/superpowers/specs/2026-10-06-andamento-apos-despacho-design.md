# Design: Andamento após o despacho (interpretação do que aconteceu depois)

**Data:** 2026-10-06
**Status:** aprovado pelo usuário (design em 4 seções no chat)

## Problema

Hoje o pipeline (`cli.py:analyze_process`) escolhe o último Despacho da árvore,
baixa o PDF e classifica o texto. Tudo que aconteceu **depois** desse despacho é
ignorado: um documento novo, um encerramento, um retorno recebido ou um pedido
já cumprido não aparecem em lugar nenhum da planilha. Consequências:

1. pendências que já foram cumpridas continuam reportadas como pendentes;
2. eventos posteriores ao despacho são invisíveis;
3. muitos processos caem em `Verificar manualmente` / `Em <destino>` sem dizer o
   estado real.

## Decisões do usuário (escopo acordado)

| Questão | Decisão |
|---|---|
| Inteligência externa (LLM) | **Não.** 100% determinístico, como hoje. |
| Saída | **Coluna nova ao lado** da `situação`; a `situação` não muda. |
| Coleta | Página primeiro; **downloads de até 2 documentos posteriores por processo** quando a árvore não decide. |
| Base | Abordagem **A** (janela pós-despacho + regras determinísticas) **+ C** (delta entre execuções como enriquecimento). Abordagem B (máquina de estados) descartada. |

## Arquitetura e fluxo

```
página pública → parse_tree (como hoje)
  → último Despacho (como hoje) → download + classificação (como hoje)
  → janela pós-despacho:
       1. nós da árvore com posição/data posterior ao despacho lido
       2. Nível 1: eventos.json decide pelo título/série/data (sem download)
       3. Nível 2: se não decidir, baixa até 2 docs posteriores →
          extrai texto → regras_andamento.json
       4. Nível 3: compara com a linha anterior do snapshot (delta)
  → coluna `andamento_apos_despacho`
  → grava planilha + espelho SQLite
```

Princípios:

- **Determinístico**: duas listas ordenadas de regex — sobre
  título/série/data da árvore (Nível 1) e sobre texto dos documentos baixados
  (Nível 2). Mesma filosofia do `regras.json`: primeira regra que casar vence.
- **A `situação` não muda.** A coluna nova é o "olhar para depois".
- **Honestidade**: nada entra na célula que não esteja na página ou no
  documento lido. Sem evento → célula vazia.

## 2. Detecção e interpretação

### 2.1 Janela pós-despacho

`documentos_apos_despacho(nodes, despacho_lido)` devolve os nós posteriores ao
despacho **realmente classificado** (não ao mais recente: se o mais recente é
restrito e o lido é o anterior, a janela inclui o próprio restrito). Critério:
`posicao > despacho.posicao` OU (`data` > `despacho.data`). Nó sem data entra
só por posição, com aviso no log.

### 2.2 Nível 1 — a árvore decide (zero download)

`config/eventos.json`: lista ordenada de padrões sobre `titulo`/`serie`/`data`
dos nós da janela. Caso o mais recente vence. Padrões iniciais:

| Padrão | `andamento_apos_despacho` |
|---|---|
| `Termo de Encerramento` | `Processo encerrado após o despacho (dd/mm/aaaa)` |
| `Devolução` / `Retorno` | `Retorno/devolução recebida (dd/mm/aaaa)` |
| `Petição` / `Ofício` / doc externo recebido | `Documento novo: <série> (dd/mm/aaaa)` |
| nenhum nó posterior | **vazia** |

Se alguma regra casar → fim, sem download.

### 2.3 Nível 2 — leitura do documento (≤ 2 downloads)

Acionado só quando o Nível 1 não decide (ex.: `Despacho` posterior, título
ambíguo). Regras:

1. **Seleção**: nós da janela, do mais recente ao mais antigo,
   `selecionavel=True`, série com potencial de texto (lista de séries
   ignoradas — `Extrato`, `Anexo` etc. — no `eventos.json`), máx. **2**.
2. **Download** reusa `download_despacho` + `extract_text_from_pdf` (passam
   pelo mesmo `RateLimiter`/retry do download principal).
3. **Classificação**: `config/regras_andamento.json` + `AndamentoEngine`
   (mesma engenharia do `RulesEngine`; campo de saída `andamento`, com
   backreference e `{}` como hoje).
4. **Sem texto** (digitalizado) → volta ao Nível 1 com o melhor sinal
   disponível, marcando `(texto não lido)`; nunca inventa.

### 2.4 Nível 3 — delta entre execuções

Se existir linha anterior no snapshot (SQLite):

- situação antiga `Aguardando retorno de X` + janela nova com retorno →
  prefixo `cumprido: ` → `cumprido: Retorno/devolução recebida (dd/mm/aaaa)`.
- situação antiga `Pendente de assinatura` + documento novo na janela →
  `cumprido: Assinatura concluída (dd/mm/aaaa)` (a interpretação "assinatura
  concluída" só é possível com a situação antiga; isolada, a árvore diria
  apenas `Documento novo: <série>`).
- Sem linha anterior (primeiro run) ou situação antiga sem pendência
  identificável → sem prefixo; o detectado nos níveis 1–2 segue valendo.

O espelho continua sendo reconstruído por inteiro; o delta usa apenas a linha
anterior imediata, não um histórico acumulado.

### 2.5 Limites de honestidade

- Documento restrito na janela → `(restrito)` só se for o único sinal.
- Ambiguidade persistente → título literal + data, nunca hipótese.
- Sem evento → vazia.

## 3. Integração

### 3.1 `ProcessRow` e espelho

- Novo campo `andamento_apos_despacho: str` (default `""`) em `ProcessRow`,
  na ordem dos `FIELDS` de `mirror.py`.
- Mudança de schema é detectada pelo `PRAGMA table_info` e recria a tabela
  (`mirror.py:57-61`) — sem migração manual. Espelho continua exato igual à
  planilha.
- Linhas de cache em `analyze_process` e `build_rows` propagam o campo.

### 3.2 Planilha (`report.py`)

- `SHEET_FIELDS` deriva de `FIELDS` → coluna aparece automaticamente.
  Cabeçalho humano: **"Andamento após despacho"**.
- `build_resumo` ganha contagem de processos com andamento detectado no
  "Resumo da última execução" (ex.: `com_andamento: N`).

### 3.3 Cache e hash

Identificador do cache passa de `"{numero}|{data}"` para
`"{numero}|{data}|{assinatura_janela}"`, onde `assinatura_janela` é
`posicao:data` do nó mais recente da árvore inteira.

- Sem evento posterior e despacho igual → hash igual → reusa linha,
  **zero download novo**.
- Documento novo posterior → hash muda → reanálise da janela (≤ 2 downloads
  nessa execução).
- **Primeira execução após o upgrade**: todos os hashes mudam (formato novo) →
  reprocesso único de toda a base; depois volta ao ritmo normal. Decisão
  consciente.
- `--force` inalterado (ignora cache).

### 3.4 Novos arquivos

| Arquivo | Papel |
|---|---|
| `src/sei_insights/config/eventos.json` | Nível 1: padrões de árvore + séries ignoradas + limite (2) |
| `src/sei_insights/config/regras_andamento.json` | Nível 2: padrões sobre texto |
| `src/sei_insights/documents/janela.py` | `documentos_apos_despacho`, `assinatura_janela`, detectores níveis 1–3 |
| `AndamentoEngine` em `config/rules.py` | motor do Nível 2, espelhando `RulesEngine` |

### 3.5 Testes (unittest)

- `tests/test_janela.py`: janela por posição/data; despacho restrito inclui a
  si mesmo; nó sem data; assinatura do cache muda com doc novo e não muda sem
  doc novo; delta (nível 3) com `prev` montado à mão.
- `tests/test_eventos.py`: cada regra do `eventos.json` com HTML fake;
  encerramento posterior vence doc genérico; coluna vazia sem evento.
- `tests/test_rules_andamento.py`: espelha `test_rules.py` para o
  `AndamentoEngine`.
- `tests/test_cli.py`: coluna com e sem valor; cache reprocessa quando a
  janela muda e não reprocessa quando não muda; propagação nas linhas de
  cache e no caminho de erro.
- `tests/test_store.py`: schema com a coluna nova (recriação automática).

### 3.6 Documentação

- `docs/como-funciona.md`: nova etapa no diagrama + seção "Andamento após o
  despacho".
- `docs/regras.md`: seção sobre `regras_andamento.json` e a coluna nova.
- `README.md`: coluna nova na descrição da planilha.

## 4. Erros, limites e escopo

### 4.1 Erros na leitura do andamento

- **Falha ao baixar doc da janela**: não derruba a linha — a análise do
  despacho principal já está pronta. Coluna cai para o melhor sinal
  disponível (Nível 1); sem sinal → ` (leitura falhou)`. Motivo detalhado só
  no log.
- **Exceção na etapa inteira**: capturada em `analyze_process`; coluna vazia,
  log WARNING. A linha nunca é perdida por causa da coluna.
- **CAPTCHA/rate-limit**: mesmos caminhos do download principal, sem atalho.

### 4.2 Limites conhecidos

- A janela mostra eventos da **árvore pública**, não tramitações internas sem
  documento.
- Máx. 2 docs por processo (configurável no `eventos.json`).
- Docs digitalizados não interpretados (sem OCR).
- Delta depende do snapshot anterior e de situação antiga preenchida.
- Reprocesso em massa na primeira execução após o upgrade.

### 4.3 Fora de escopo

- LLM / modelos de linguagem.
- OCR.
- Alterar o significado da coluna `situação` ou a ordem do `regras.json`
  (salvo conflito apontado por teste de regressão — aí, nova discussão).
- Histórico acumulado entre execuções (o espelho continua snapshot único).
- Download ilimitado.

### 4.4 Riscos vigilados

1. Séries do SEI variam entre órgãos → fallback honesto
   (`Documento novo: <título>`) em vez de não casar nada.
2. Reprocesso em massa × rate-limit → ordem sequencial + log de progresso
   existentes.
3. Regex genérica demais no Nível 2 → específicas primeiro, genéricas no fim,
   com testes espelhando exemplos reais (disciplina do `regras.md`).
