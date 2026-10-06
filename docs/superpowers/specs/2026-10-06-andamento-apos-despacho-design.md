# Design: Andamento após o despacho (interpretação do que aconteceu depois)

**Data:** 2026-10-06
**Status:** aprovado pelo usuário (design em 4 seções no chat); revisão de
bugs e brechas incorporada em 2026-10-06 (17 correções validadas contra o
código)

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

## 1. Arquitetura e fluxo

```
página pública → parse_tree (como hoje)
  → último Despacho (como hoje) → download + classificação (como hoje)
  → janela pós-despacho:
       1. nós da árvore com posição/data posterior ao despacho lido
       2. Nível 1: regras CONCLUSIVAS do eventos.json (sem download)
       3. Nível 2: se não decidir, baixa até 2 docs posteriores →
          extrai texto → regras_andamento.json
       4. Nível 3: compara com a linha anterior do snapshot (delta)
       5. fallback honesto da árvore se nada decidiu
  → coluna `andamento_apos_despacho`
  → grava planilha + espelho SQLite
```

Princípios:

- **Determinístico**: duas listas ordenadas de regex — sobre
  título/série/data da árvore (Nível 1) e sobre texto dos documentos baixados
  (Nível 2). Mesma filosofia do `regras.json`. Precedência fixa: nós da
  janela do mais recente ao mais antigo; em cada nó, as regras na ordem do
  arquivo; o primeiro par (nó, regra) que casar vence.
- **A `situação` não muda.** A coluna nova é o "olhar para depois".
- **Honestidade**: nada entra na célula que não esteja na página ou no
  documento lido. Sem evento → célula vazia.

## 2. Detecção e interpretação

### 2.1 Janela pós-despacho

`documentos_apos_despacho(nodes, despacho_lido)` devolve os nós posteriores ao
despacho **realmente classificado** (não ao mais recente: se o mais recente é
restrito e o lido é o anterior, a janela inclui o próprio restrito). Critério:

- **Régua primária = posição**: `posicao > despacho.posicao` (ordem de
  renderização/inclusão na árvore).
- **Desempate por data**: `data` do nó posterior à do despacho segundo
  `_data_ordem` (conversão `dd/mm/aaaa` → ordinal, `tree.py:18`) — **nunca**
  comparação de string crua (`"01/10/2026" > "31/09/2026"` seria falso).
- Nó sem data legível entra só por posição, com aviso no log.

### 2.2 Nível 1 — a árvore decide (zero download)

`eventos.json` (raiz do repositório): lista ordenada de padrões sobre
`titulo`/`serie`/`data` dos nós da janela. O Nível 1 só contém regras
**conclusivas** — as que respondem sem ler texto. Precedência: nós do mais
recente ao mais antigo (o mais recente é testado primeiro, por isso ele
"vence" em empates de casamento); em cada nó, regras na ordem do arquivo.

| Padrão (conclusivo) | `andamento_apos_despacho` |
|---|---|
| `Termo de Encerramento` | `Termo de Encerramento (dd/mm/aaaa)` |
| `Devolução` / `Retorno` | `Retorno/devolução recebida (dd/mm/aaaa)` |
| `Despacho` restrito (sem checkbox, `selecionavel=False`) | `Novo despacho (restrito, não lido) (dd/mm/aaaa)` |
| nenhum nó posterior | **vazia** |

- **Termo de Encerramento**: mensagem literal e datada, nunca "Processo
  encerrado". Se o termo é o **último** nó, `processo_encerrado`
  (cli.py:253) intercepta antes e a linha sai pela rota de encerramento
  existente; se o termo está **na janela** (não é o último), o processo não
  está encerrado e afirmá-lo seria falso. O destaque com a data informa sem
  inventar.
- **Docs genéricos não decidem aqui** (Petição, Ofício, Despacho público,
  séries variadas): o que interessa é o conteúdo, não o rótulo — eles seguem
  para o Nível 2. O fallback `Documento novo: <série>` ficou **depois** do
  Nível 2 (§2.3.4), para não decidir cedo demais.

Se alguma regra conclusiva casar → fim, sem download.

### 2.3 Nível 2 — leitura do documento (≤ 2 downloads)

Acionado só quando o Nível 1 não decide (janela com doc genérico, `Despacho`
posterior etc.). Regras:

1. **Seleção**: nós da janela, do mais recente ao mais antigo,
   `selecionavel=True`, série com potencial de texto (lista de séries
   ignoradas — `Extrato`, `Anexo` etc. — no `eventos.json`), máx. **2**.
2. **Download**: reusa `download_despacho` + `extract_text_from_pdf`, com
   três correções em relação ao fluxo atual:
   - a etapa de localização da âncora (`_DESPACHO_ROW_JS`, sei_client.py:1392)
     filtra títulos contendo "despacho" e retornaria `None` para Ofício/
     Petição → generalizar para localizar a âncora pelo **número do checkbox
     alvo** (`DocNode.numero`, que é a chave do checkbox — cli.py:342),
     válida para qualquer série;
   - chamar `rate_limiter.wait()` (mesma instância do cliente) **antes de
     cada download** da janela — o fluxo modal atual não passa pelo
     RateLimiter (os únicos `wait()` hoje são os das chamadas de página:
     sei_client.py:787, 946, 1268);
   - **`try/except` por documento**: `download_despacho` LANÇA `RuntimeError`
     após `PDF_ATTEMPTS` (sei_client.py:1558) → capturar por documento,
     WARNING no log e seguir para o próximo candidato/fallback. A exceção
     nunca propaga para `analyze_process`.
3. **Classificação**: `regras_andamento.json` + `AndamentoEngine` (mesma
   engenharia do `RulesEngine`; campo de saída `andamento`, com
   backreference e `{}` como hoje).
4. **Fallback (nada decidiu)** — descreve o nó **mais recente** da janela:
   `Documento novo: <série> (dd/mm/aaaa)`, com um sufixo quando caber
   **nesse mesmo nó**:
   - `(texto não lido)`: PDF baixado mas sem texto extraível (digitalizado);
   - `(leitura falhou)`: download desse nó falhou (timeout/RuntimeError);
   - `(restrito)`: nó sem checkbox (`selecionavel=False`);
   - série ignorada ou tentativa feita apenas em nós mais antigos → sem
     sufixo.
   Nunca hipótese: o que não foi lido não é afirmado. A série é a primeira
   palavra do rótulo (`DocNode.serie`).

### 2.4 Nível 3 — delta entre execuções

Se existir linha anterior no snapshot (SQLite):

- O mapeamento é uma **whitelist determinística** na seção `cumprimentos` do
  `eventos.json`: cada situação antiga (regex) indica qual evento da janela a
  satisfaz. Situação antiga fora da whitelist → sem prefixo (nada é
  presumido).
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

- Restrição é qualificador, nunca ação: aparece como `(restrito)` no
  fallback (§2.3.4) ou na regra conclusiva de Despacho restrito (§2.2), e
  só quando for o sinal disponível.
- Ambiguidade persistente → título literal + data, nunca hipótese.
- Sem evento → vazia.
- **Rotas especiais de `analyze_process` mantêm a coluna vazia**, sem cálculo
  de janela: processo encerrado (último nó = Termo), `Sem despacho público` e
  linhas de erro — a informação já está em `situacao`/log. Despacho com texto
  não extraível **não** entra nesse grupo: a janela segue a árvore e a coluna
  é calculada normalmente (o texto do despacho lido não participa da janela).

## 3. Integração

### 3.1 `ProcessRow` e espelho

- Campo novo `andamento_apos_despacho: str = ""` em `ProcessRow`. Como tem
  default, ele deve ser o **último campo da dataclass** (senão `TypeError:
  non-default argument follows default argument`). Na lista `FIELDS` ele
  entra logo **após `situacao`** (ordem da planilha); as duas posições são
  independentes porque todas as construções usam kwargs.
- Pontos que constroem `ProcessRow` e precisam propagar o campo:
  `mirror.py:80` (zip com `FIELDS` — automático); `cli.py` — ramo de cache
  (copiar `prev.andamento_apos_despacho`), encerramento, sem-despacho,
  erro e análise principal; helpers `row()` de `test_cli.py` e fábricas de
  `test_report.py`/`test_store.py` continuam válidos pelo default `""`.
- **Mudança aditiva de schema (esta mudança)**: em `MirrorStore.open()`
  (mirror.py:57-61) comparar colunas por **conjunto**, não por ordem:
  - faltando coluna(s) e nenhuma removida → `ALTER TABLE processes ADD
    COLUMN <nome> TEXT DEFAULT ''` — **preserva as linhas**, que é a condição
    de existência do Nível 3 (`load_snapshot` roda depois do `open()`; o DROP
    atual apagaria o snapshot e o primeiro delta contaria tudo como novo);
  - coluna removida/renomeada → `DROP TABLE` + recriar (perda do snapshot
    aceita só aqui — mudança quebradora);
  - mesmo conjunto em ordem diferente → nenhuma ação (`load_snapshot` faz
    `SELECT` explícito pelos nomes de `FIELDS`, `mirror.py:76`; a ordem
    física da tabela é irrelevante, inclusive no INSERT de
    `replace_snapshot`).
  O `DEFAULT ''` é obrigatório para as linhas antigas: sem ele o valor lido
  é `None` e vaza para a planilha.

### 3.2 Planilha (`report.py`)

- `SHEET_FIELDS` deriva de `FIELDS` (exclui só `data_execucao`) → a coluna
  aparece automaticamente, logo após `situacao`.
- Cabeçalho: `_fill_sheet` grava os **nomes crus** dos campos como primeira
  linha (report.py:42) → o cabeçalho será `andamento_apos_despacho`,
  consistente com as demais colunas. Humanizar cabeçalhos seria mudança em
  todas as colunas — fora de escopo.
- `build_resumo` ganha contagem de processos com andamento detectado no
  "Resumo da última execução" (ex.: `com_andamento: N`). As células do
  resumo são conferidas por rótulo em `test_report.py` → linha nova não
  desloca nada; o que quebra são headers e `max_column` (§3.5).

### 3.3 Cache e hash

Identificador do cache passa de `"{numero}|{data}"` para
`"{numero}|{data}|{assinatura_janela}"`, onde:

- a identidade base continua sendo o nó **mais recente** da árvore
  (`mais_recente.numero or 'restrito'|mais_recente.data` — cli.py:321, não o
  nó lido);
- `assinatura_janela` = `"{posicao}:{data}"` da **última linha** da árvore
  (nó de maior `posicao`).

| Situação | Efeito |
|---|---|
| Sem evento posterior e despacho igual | hash igual → reusa linha, **zero download novo** |
| Documento novo posterior (ou qualquer inserção/remoção que desloque posições) | hash muda → reanálise da janela (≤ 2 downloads nessa execução) |
| Edição de título de nó do meio sem troca de posição/data | hash **não** muda — limite aceito (§4.2) |
| Rotas especiais (encerrado `encerrado\|numero\|data`; sem-despacho/erro `""`) | formato atual mantido; nenhuma calcula janela (§2.5) |

- **Primeira execução após o upgrade**: todos os hashes mudam (formato novo)
  → reprocesso único de toda a base, com re-download de ~1 PDF por processo
  (CAPTCHA × N na primeira run). Decisão consciente do usuário; depois volta
  ao ritmo normal.
- `--force` inalterado (ignora cache).

### 3.4 Novos arquivos

Configuração na **raiz do repositório**, mesmo padrão do `regras.json`
(`REGRAS_JSON = Path("regras.json")` em `config/__init__.py`), com constantes
novas `EVENTOS_JSON` e `REGRAS_ANDAMENTO_JSON` no mesmo arquivo:

| Arquivo | Papel |
|---|---|
| `eventos.json` (raiz) | Nível 1: padrões conclusivos de árvore + séries ignoradas + limite (2) + seção `cumprimentos` (Nível 3) |
| `regras_andamento.json` (raiz) | Nível 2: padrões sobre texto |
| `src/sei_insights/documents/janela.py` | `documentos_apos_despacho`, `assinatura_janela`, detectores níveis 1–3 |
| `AndamentoEngine` em `config/rules.py` | motor do Nível 2, espelhando `RulesEngine` |

### 3.5 Testes (unittest)

- `tests/test_janela.py`: janela por posição (`_data_ordem`, nunca string
  crua); despacho restrito inclui a si mesmo; nó sem data; assinatura do
  cache muda com doc novo/inserção e não muda sem mudança; delta (nível 3)
  com `prev` montado à mão.
- `tests/test_eventos.py`: cada regra do `eventos.json` com HTML fake; termo
  na janela (não último) emite mensagem datada e vence doc genérico mais
  antigo; termo como último nó continua caindo na rota `processo_encerrado`
  (caminho existente); despacho restrito posterior; coluna vazia sem evento;
  fallback `Documento novo` só após o Nível 2 (e com os sufixos de §2.3.4).
- `tests/test_rules_andamento.py`: espelha `test_rules.py` para o
  `AndamentoEngine`.
- `tests/test_cli.py`: helpers `row()` seguem válidos (default `""`); coluna
  com e sem valor; cache reprocessa quando a assinatura da janela muda e não
  reprocessa quando não muda; propagação nas linhas de cache (reaproveita
  `prev`), de encerramento, de erro e no caminho de análise; exceção de
  download do Nível 2 não derruba a linha.
- `tests/test_store.py`: `DEFAULT_SCHEMA` atualizado com a coluna (após
  `situacao`); migração **aditiva** preserva as linhas do snapshot (Nível 3
  vivo) e preenche `''`; remoção de coluna ainda recria a tabela (teste
  existente `test_open_recria_tabela_quando_schema_mudou` continua passando);
  leitura de linha antiga não vira `None`.
- `tests/test_report.py`: **quebra com a coluna nova** — `max_column == 9`
  (linha 40) vira `10` e a lista exata de headers (linhas 43-47) ganha
  `andamento_apos_despacho` após `situacao`; `build_resumo` com
  `com_andamento`.

### 3.6 Documentação

- `docs/como-funciona.md`: nova etapa no diagrama + seção "Andamento após o
  despacho".
- `docs/regras.md`: seções sobre `eventos.json` (Nível 1 + `cumprimentos`) e
  `regras_andamento.json` (Nível 2), além da coluna nova.
- `README.md`: coluna nova na descrição da planilha.

## 4. Erros, limites e escopo

### 4.1 Erros na leitura do andamento

- **Falha ao baixar doc da janela**: `download_despacho` LANÇA `RuntimeError`
  após `PDF_ATTEMPTS` (sei_client.py:1558) → o `try/except` é **por
  documento**, dentro da seleção do Nível 2: WARNING no log, próximo
  candidato e, no fim, fallback do §2.3.4 (`(leitura falhou)`). A análise do
  despacho principal já está pronta e a linha nunca é perdida.
- **Exceção na etapa inteira**: capturada em `analyze_process`; coluna vazia,
  log WARNING. A linha nunca é perdida por causa da coluna.
- **CAPTCHA/rate-limit**: cada download da janela chama
  `rate_limiter.wait()` (mesma instância do download principal) antes de
  disparar o modal; sem atalho.

### 4.2 Limites conhecidos

- A janela mostra eventos da **árvore pública**, não tramitações internas sem
  documento.
- Máx. 2 docs por processo (configurável no `eventos.json`).
- Docs digitalizados não interpretados (sem OCR).
- Delta depende do snapshot anterior e de situação antiga preenchida.
- Reprocesso em massa na primeira execução após o upgrade (~1 PDF por
  processo, CAPTCHA × N — §3.3).
- Sinal conclusivo mais antigo pode vencer doc genérico mais recente (docs
  genéricos não interrompem o Nível 1) — a data na célula deixa a ordem
  visível.
- Edição de título de nó do meio não muda a assinatura do cache (§3.3).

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
2. Reprocesso em massa × rate-limit/CAPTCHA (§3.3) → ordem sequencial + log
   de progresso existentes; observar limite do SEI.
3. Regex genérica demais no Nível 2 → específicas primeiro, genéricas no fim,
   com testes espelhando exemplos reais (disciplina do `regras.md`).
4. Localização/marcação de âncora generalizada (§2.3.2) pode variar no HTML
   de `#tblDocumentos` entre órgãos → manter `save_debug` nos pontos de
   falha e testar com HTML fake de cada variação observada.
