# Andamento Após o Despacho Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a deterministic `andamento_apos_despacho` column that reports what happened after the last read Despacho (tree events, limited document reads, and snapshot delta) without changing the existing `situacao` classification.

**Architecture:** Parse the public tree as today, pick/read the last Despacho as today, then compute a post-despacho window over `DocNode`s after the read despacho. Resolve the window with three deterministic levels: (1) conclusive tree rules from `eventos.json`, (2) download/read up to 2 later selectable text-capable docs and classify with `regras_andamento.json` via a small `AndamentoEngine`, (3) enrich with a deterministic whitelist delta against the previous snapshot row. Persist the result as a new column (after `situacao`) in the spreadsheet and the SQLite mirror.

**Tech Stack:** Python 3, dataclasses, sqlite3, openpyxl, BeautifulSoup/Playwright (existing), unittest (`python -m unittest`).

**Spec:** `docs/superpowers/specs/2026-10-06-andamento-apos-despacho-design.md`

## Global Constraints

- Deterministic only: no LLM, no OCR, no network beyond existing SEI Playwright flow.
- `situacao` meaning/order stays unchanged; `andamento_apos_despacho` is additive and informational.
- Config files live at repository root, same pattern as `regras.json` (`config/__init__.py` constants).
- Public API/behavior preserved except the additive column and the cache-key format change described by the spec.
- The cache identity base remains the most recent Despacho (`mais_recente.numero or 'restrito'|mais_recente.data`); the new suffix is the tree window signature.
- SQLite migration must be additive when only columns are added (preserve rows for Nível 3 delta). `ALTER TABLE ADD COLUMN` appends physically; logical FIELDS order is authoritative because SELECT/INSERT name columns explicitly.
- Max 2 post-despacho document downloads per process, only when Nível 1 does not decide.
- Special routes keep `andamento_apos_despacho` empty: encerrado (last node Termo), `Sem despacho público`, error rows. `Texto não extraível (digitalizado?)` still computes the window.
- Tests use `unittest` and existing test style/helpers.

## Gaps found during spec verification (resolved by this plan)

- **Migration physical order:** SQLite cannot insert a column in the middle. The plan adds the missing column with `ALTER TABLE ... ADD COLUMN andamento_apos_despacho TEXT DEFAULT ''` (appended physically) and treats “same set, different order” as no-op because `mirror.load_snapshot/replace_snapshot` use explicit field names.
- **Nível 3 cumprimento schema:** spec text mixes “prefix” and “rephrase”. The plan defines explicit cumprimento rules with `quando_situacao_anterior` + (`quando_andamento_contem` OR `quando_ha_evento`) + `resultado` template, so both cases are deterministic.
- **Nível 1/2 ordering:** window nodes are evaluated most-recent-first by `(_data_ordem(data), posicao)` descending (same chronology rule as `tree.py`).
- **`download_despacho` anchor:** current JS finds the “last despacho” anchor by text; generic docs must be located by checkbox number. The plan generalizes the anchor check to the target checkbox number and adds `rate_limiter.wait()` before the modal download.
- **Wiring:** `analyze_process`/`build_rows`/`main` gain explicit eventos+andamento config/engine parameters.

## File Structure

- Modify: `src/sei_insights/storage/mirror.py` — add `andamento_apos_despacho` field (last in dataclass), insert into `FIELDS` after `situacao`, make schema migration additive.
- Modify: `src/sei_insights/storage/report.py` — include new column automatically (via FIELDS) and add `com_andamento` to resumo.
- Modify: `src/sei_insights/config/__init__.py` — add `EVENTOS_JSON`, `REGRAS_ANDAMENTO_JSON` constants.
- Modify: `src/sei_insights/config/rules.py` — add `AndamentoEngine` (small text-pattern engine returning andamento string).
- Create: `src/sei_insights/documents/janela.py` — window selection, signature, Nível 1/2/3 detection.
- Modify: `src/sei_insights/clients/sei_client.py` — generalize `download_despacho` to locate by checkbox number and wait rate limiter.
- Modify: `src/sei_insights/cli.py` — compute/pass andamento in cache/error/normal paths; include signature in hash; wire configs.
- Create: `eventos.json` — Nível 1 conclusivo rules, ignored series, limit, cumprimentos.
- Create: `regras_andamento.json` — Nível 2 text rules.
- Modify tests: `tests/test_store.py`, `tests/test_report.py`, `tests/test_cli.py`.
- Create tests: `tests/test_rules_andamento.py`, `tests/test_janela.py`, `tests/test_eventos.py`.
- Modify docs: `docs/como-funciona.md`, `docs/regras.md`, `README.md`.

---

### Task 1: Add `andamento_apos_despacho` to the storage model and migrate additively

**Files:**
- Modify: `src/sei_insights/storage/mirror.py`
- Test: `tests/test_store.py`

- [ ] **Step 1: Update the store tests for the new field and additive migration**

Replace `tests/test_store.py` with:

```python
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sei_insights.storage.mirror import FIELDS, MirrorStore, ProcessRow, despacho_hash


def row(numero: str, situacao: str = "X", hash_: str = "h", andamento: str = "") -> ProcessRow:
    return ProcessRow(
        numero=numero,
        data_execucao="2026-09-22 10:00:00",
        data_ultimo_despacho="15/09/2026",
        situacao=situacao,
        destino="SGA",
        acao_esperada="validar",
        pendencia_curta="pend",
        link_process="url",
        status_coleta="concluído",
        hash_ultimo_despacho=hash_,
        andamento_apos_despacho=andamento,
    )


DEFAULT_SCHEMA = [
    "numero", "data_execucao", "data_ultimo_despacho", "situacao",
    "andamento_apos_despacho", "destino", "acao_esperada", "pendencia_curta",
    "status_coleta", "hash_ultimo_despacho", "link_process",
]


class StoreTest(unittest.TestCase):
    def _store(self, tmp):
        store = MirrorStore(Path(tmp) / "db.sqlite3")
        store.open()
        return store

    def test_open_migra_aditivo_preservando_snapshot(self):
        """Banco antigo sem a coluna nova ganha a coluna e preserva as linhas."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            conn = sqlite3.connect(str(path))
            conn.execute(
                "CREATE TABLE processes ("
                "numero TEXT, data_execucao TEXT, data_ultimo_despacho TEXT, "
                "situacao TEXT, destino TEXT, acao_esperada TEXT, "
                "pendencia_curta TEXT, status_coleta TEXT, "
                "hash_ultimo_despacho TEXT, link_process TEXT, PRIMARY KEY (numero))"
            )
            conn.execute(
                "INSERT INTO processes VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("001", "2026-09-22 10:00:00", "15/09/2026", "Aguardando retorno",
                 "SGA", "validar", "pend", "concluído", "h", "url"),
            )
            conn.commit()
            conn.close()

            store = MirrorStore(path)
            store.open()
            snap = store.load_snapshot()
            self.assertEqual(set(snap), {"001"})
            self.assertEqual(snap["001"].situacao, "Aguardando retorno")
            self.assertEqual(snap["001"].andamento_apos_despacho, "")
            # coluna existe no schema (ordem física pode diferir por ADD COLUMN)
            cols = [r[1] for r in store.conn.execute("PRAGMA table_info(processes)")]
            self.assertEqual(set(cols), set(DEFAULT_SCHEMA))
            store.close()

    def test_open_recria_tabela_quando_schema_removeu_coluna(self):
        """Schema com coluna removida/renomeada é recriado (mudança quebradora)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            conn = sqlite3.connect(str(path))
            conn.execute(
                "CREATE TABLE processes (numero TEXT, data_analise TEXT, "
                "titulo TEXT, PRIMARY KEY (numero))"
            )
            conn.execute("INSERT INTO processes (numero) VALUES ('001')")
            conn.commit()
            conn.close()
            store = MirrorStore(path)
            store.open()
            cols = [r[1] for r in store.conn.execute("PRAGMA table_info(processes)")]
            self.assertEqual(set(cols), set(DEFAULT_SCHEMA))
            self.assertEqual(store.load_snapshot(), {})  # dados antigos descartados
            store.close()

    def test_replace_espelho_reconstroi_inteiro(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.replace_snapshot([row("001", "A", andamento="x"), row("002", "B")])
            snap = store.load_snapshot()
            self.assertEqual(set(snap), {"001", "002"})
            self.assertEqual(snap["001"].andamento_apos_despacho, "x")
            # reconstrução: remove antigo e insere atual
            store.replace_snapshot([row("002", "B2"), row("003", "C")])
            snap = store.load_snapshot()
            self.assertEqual(set(snap), {"002", "003"})
            self.assertEqual(snap["002"].situacao, "B2")
            store.close()

    def test_load_snapshot_vazio(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            self.assertEqual(store.load_snapshot(), {})
            store.close()

    def test_hash_deterministico_e_sensivel(self):
        self.assertEqual(despacho_hash("12345|15/09/2026"),
                         despacho_hash("12345|15/09/2026"))
        self.assertNotEqual(despacho_hash("12345|15/09/2026"),
                            despacho_hash("12346|15/09/2026"))
```

- [ ] **Step 2: Run the store tests to confirm they fail for the expected reason**

Run: `python -m unittest tests.test_store -v`
Expected: FAIL because `ProcessRow` has no `andamento_apos_despacho` / FIELDS differ.

- [ ] **Step 3: Implement the model and additive migration**

Edit `src/sei_insights/storage/mirror.py` to:

```python
from __future__ import annotations

import hashlib
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("sei-insights")

FIELDS = [
    "numero", "data_execucao", "data_ultimo_despacho", "situacao",
    "andamento_apos_despacho", "destino", "acao_esperada", "pendencia_curta",
    "status_coleta", "hash_ultimo_despacho", "link_process",
]

CREATE_PROCESSES = (
    "CREATE TABLE IF NOT EXISTS processes ("
    + ", ".join(f"{f} TEXT" for f in FIELDS)
    + ", PRIMARY KEY (numero))"
)


@dataclass(slots=True)
class ProcessRow:
    numero: str
    data_execucao: str
    data_ultimo_despacho: str
    situacao: str
    destino: str
    acao_esperada: str
    pendencia_curta: str
    status_coleta: str
    hash_ultimo_despacho: str
    link_process: str
    andamento_apos_despacho: str = ""


def despacho_hash(identificador: str) -> str:
    return hashlib.sha256(identificador.encode("utf-8")).hexdigest()


class MirrorStore:
    """Espelho SQLite exatamente igual à planilha (fonte da verdade)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.conn: Optional[sqlite3.Connection] = None

    def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(CREATE_PROCESSES)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(processes)")]
        if cols != FIELDS:
            missing = [f for f in FIELDS if f not in cols]
            removed = [c for c in cols if c not in FIELDS]
            if missing and not removed:
                # Aditivo: preserva snapshot (Nível 3 depende dele). ADD COLUMN
                # só anexa ao fim fisicamente; a ordem lógica é FIELDS e o
                # SELECT/INSERT nomeiam colunas explicitamente.
                for col in missing:
                    self.conn.execute(
                        f"ALTER TABLE processes ADD COLUMN {col} TEXT DEFAULT ''"
                    )
            elif removed or (missing and removed):
                # Mudança quebradora (renomeação/remoção): recria a tabela.
                self.conn.execute("DROP TABLE processes")
                self.conn.execute(CREATE_PROCESSES.replace("IF NOT EXISTS ", ""))
            # else: mesmo conjunto, ordem física diferente -> no-op
        self.conn.commit()

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def _require(self) -> sqlite3.Connection:
        if self.conn is None:
            raise RuntimeError("MirrorStore não aberto")
        return self.conn

    def load_snapshot(self) -> dict[str, ProcessRow]:
        conn = self._require()
        cur = conn.execute(
            f"SELECT {', '.join(FIELDS)} FROM processes"
        )
        snapshot: dict[str, ProcessRow] = {}
        for values in cur.fetchall():
            r = ProcessRow(**dict(zip(FIELDS, values)))
            snapshot[r.numero] = r
        return snapshot

    def replace_snapshot(self, rows: list[ProcessRow]) -> None:
        conn = self._require()
        conn.execute("DELETE FROM processes")
        if rows:
            placeholders = ", ".join("?" for _ in FIELDS)
            conn.executemany(
                f"INSERT INTO processes ({', '.join(FIELDS)}) "
                f"VALUES ({placeholders})",
                [tuple(getattr(r, f) for f in FIELDS) for r in rows],
            )
        conn.commit()
```

- [ ] **Step 4: Run the store tests**

Run: `python -m unittest tests.test_store -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/sei_insights/storage/mirror.py tests/test_store.py
git commit -m "feat: add andamento_apos_despacho to mirror schema"
```

---

### Task 2: Update spreadsheet/report for the new column and resumo count

**Files:**
- Modify: `src/sei_insights/storage/report.py`
- Test: `tests/test_report.py`

- [ ] **Step 1: Update report tests**

Replace `tests/test_report.py` with:

```python
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

from sei_insights.storage.report import build_resumo, write_spreadsheet
from sei_insights.storage.mirror import FIELDS, ProcessRow


def row(numero: str, situacao: str = "Na CTI", status: str = "concluído",
        andamento: str = "") -> ProcessRow:
    return ProcessRow(
        numero=numero, data_execucao="29/09/2026 16:45:12",
        data_ultimo_despacho="15/09/2026",
        situacao=situacao, destino="", acao_esperada="", pendencia_curta="",
        link_process="url", status_coleta=status, hash_ultimo_despacho="h",
        andamento_apos_despacho=andamento,
    )


def _celula(ws, rotulo: str, coluna: int = 2):
    """Valor da primeira linha cuja coluna A == rotulo, na coluna dada."""
    for r in range(1, ws.max_row + 1):
        if ws.cell(row=r, column=1).value == rotulo:
            return ws.cell(row=r, column=coluna).value
    raise KeyError(rotulo)


class ReportTest(unittest.TestCase):
    def test_abas_e_estrutura_principal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.xlsx"
            rows = [row("001", "Na CTI"), row("002", "Pendente de assinatura")]

            write_spreadsheet(path, rows, build_resumo(rows, [], "29/09/2026 16:45:12"))
            wb = load_workbook(path)
            self.assertEqual(wb.sheetnames, ["Aba principal", "Resumo da última execução"])

            principal = wb["Aba principal"]
            self.assertEqual(principal.max_row, len(rows) + 1)
            self.assertEqual(principal.max_column, 10)
            headers = [principal.cell(row=1, column=c).value
                       for c in range(1, principal.max_column + 1)]
            self.assertEqual(headers, [
                "numero", "data_ultimo_despacho", "situacao",
                "andamento_apos_despacho",
                "destino", "acao_esperada", "pendencia_curta", "status_coleta",
                "hash_ultimo_despacho", "link_process",
            ])
            self.assertNotIn("data_execucao", headers)
            self.assertEqual(principal.cell(row=2, column=1).value, "001")
            self.assertEqual(principal.cell(row=2, column=4).value, "")
            # O espelho/DB continua com data_execucao: nada foi mexido lá.
            self.assertIn("data_execucao", FIELDS)
            wb.close()

    def test_resumo_da_ultima_execucao_em_blocos(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resumo.xlsx"
            rows = [row("001", "Na CTI", andamento="Retorno/devolução recebida (01/10/2026)"),
                    row("002", "Pendente de assinatura")]
            novos = [row("002", "Pendente de assinatura")]

            write_spreadsheet(
                path, rows,
                build_resumo(rows, novos, "29/09/2026 16:45:12",
                             "20/08/2026 a 29/09/2026"),
            )
            wb = load_workbook(path)
            res = wb["Resumo da última execução"]
            self.assertEqual(res["A1"].value, "Resumo da última execução")
            self.assertEqual(res["A2"].value, "Data e hora da execução")
            self.assertEqual(res["B2"].value, "29/09/2026 16:45:12")
            self.assertEqual(res["A3"].value, "Período pesquisado")
            self.assertEqual(res["B3"].value, "20/08/2026 a 29/09/2026")
            self.assertEqual(_celula(res, "Total de processos"), 2)
            self.assertEqual(_celula(res, "Novos"), 1)
            self.assertEqual(_celula(res, "Com andamento após o despacho"), 1)
            # Tabelas em colunas Rotulo|Quantidade, uma linha por categoria.
            self.assertEqual(_celula(res, "Na CTI"), 1)
            self.assertEqual(_celula(res, "Pendente de assinatura"), 1)
            wb.close()

    def test_status_tambem_em_tabela(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.xlsx"
            rows = [row("001", status="concluído"),
                    row("002", status="concluído (cache)"),
                    row("003", status="erro: x")]
            write_spreadsheet(path, rows, build_resumo(rows, [], "29/09/2026 16:45:12"))
            wb = load_workbook(path)
            res = wb["Resumo da última execução"]
            self.assertEqual(_celula(res, "concluído"), 1)
            self.assertEqual(_celula(res, "concluído (cache)"), 1)
            self.assertEqual(_celula(res, "erro: x"), 1)
            wb.close()

    def test_resultado_vazio_escreve_workbook_valido(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vazio.xlsx"
            write_spreadsheet(path, [], build_resumo([], [], ""))
            wb = load_workbook(path)
            self.assertEqual(wb.sheetnames, ["Aba principal", "Resumo da última execução"])
            self.assertEqual(wb["Aba principal"].max_row, 1)
            self.assertEqual(wb["Resumo da última execução"]["A1"].value,
                             "Resumo da última execução")
            self.assertEqual(
                _celula(wb["Resumo da última execução"], "Total de processos"), 0)
            wb.close()

    def test_numero_de_processo_forcado_como_texto(self):
        """Números de processo ('21260.002715/2026-53') contêm '-', '.', '/'.
        O Excel os trataria como número/erro; a célula deve usar formato Texto."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "texto.xlsx"
            rows = [row("21260.002715/2026-53"), row("21260.002716/2026-54")]
            write_spreadsheet(path, rows, build_resumo(rows, rows[:1], ""))
            wb = load_workbook(path)
            principal = wb["Aba principal"]
            for ws_row in principal.iter_rows(min_row=1, max_row=principal.max_row,
                                              min_col=1, max_col=principal.max_column):
                for cell in ws_row:
                    self.assertEqual(
                        cell.number_format, "@",
                        f"Aba principal!{cell.coordinate} deveria usar formato Texto",
                    )
            wb.close()
```

- [ ] **Step 2: Run report tests to confirm failure**

Run: `python -m unittest tests.test_report -v`
Expected: FAIL (column count/headers/resumo key).

- [ ] **Step 3: Implement report changes**

Edit `src/sei_insights/storage/report.py`:

```python
from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font

from sei_insights.storage.mirror import FIELDS, ProcessRow

# A planilha não repete data_execucao em cada linha (fica no Resumo da última
# execução); o espelho/DB continua com a coluna — mirror.FIELDS não muda.
SHEET_FIELDS = [f for f in FIELDS if f != "data_execucao"]

TEXT_FORMAT = "@"
TITLE_FONT = Font(bold=True, size=14)
SECTION_FONT = Font(bold=True)
HEADER_FONT = Font(bold=True)


def build_resumo(
    rows: list[ProcessRow],
    novos: list[ProcessRow],
    data_execucao: str = "",
    periodo: str = "",
) -> dict:
    por_situacao: dict[str, int] = {}
    por_status: dict[str, int] = {}
    com_andamento = 0
    for r in rows:
        por_situacao[r.situacao] = por_situacao.get(r.situacao, 0) + 1
        por_status[r.status_coleta] = por_status.get(r.status_coleta, 0) + 1
        if r.andamento_apos_despacho:
            com_andamento += 1
    return {
        "data_execucao": data_execucao,
        "periodo": periodo,
        "total": len(rows),
        "novos": len(novos),
        "com_andamento": com_andamento,
        "por_situacao": por_situacao,
        "por_status": por_status,
    }


def _fill_sheet(sheet, rows: list[ProcessRow], fields: list[str]) -> None:
    sheet.append(fields)
    for r in rows:
        sheet.append([getattr(r, f) for f in fields])
    for ws_row in sheet.iter_rows(
        min_row=1, max_row=sheet.max_row, min_col=1, max_col=sheet.max_column
    ):
        for cell in ws_row:
            cell.number_format = TEXT_FORMAT


def _write_resumo_sheet(wb, resumo: dict) -> None:
    res = wb.create_sheet("Resumo da última execução")
    res.append(["Resumo da última execução"])
    res["A1"].font = TITLE_FONT
    res.append(["Data e hora da execução", resumo["data_execucao"]])
    res.append(["Período pesquisado", resumo["periodo"]])
    res.append([])
    res.append(["Visão geral"])
    res.cell(row=res.max_row, column=1).font = SECTION_FONT
    res.append(["Total de processos", resumo["total"]])
    res.append(["Novos", resumo["novos"]])
    res.append(["Com andamento após o despacho", resumo["com_andamento"]])
    res.append([])
    for rotulo, counts in (
        ("Por situação", resumo["por_situacao"]),
        ("Por status", resumo["por_status"]),
    ):
        res.append([rotulo])
        res.cell(row=res.max_row, column=1).font = SECTION_FONT
        res.append(["Classificação", "Quantidade"])
        res.cell(row=res.max_row, column=1).font = HEADER_FONT
        res.cell(row=res.max_row, column=2).font = HEADER_FONT
        for key, value in counts.items():
            res.append([key, value])
        res.append([])
    for ws_row in res.iter_rows(
        min_row=1, max_row=res.max_row, min_col=1, max_col=2
    ):
        for cell in ws_row:
            cell.number_format = TEXT_FORMAT


def write_spreadsheet(
    path: Path,
    rows: list[ProcessRow],
    resumo: dict,
) -> None:
    wb = Workbook()
    principal = wb.active
    principal.title = "Aba principal"
    _fill_sheet(principal, rows, SHEET_FIELDS)
    _write_resumo_sheet(wb, resumo)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(path))
    wb.close()
```

- [ ] **Step 4: Run report tests**

Run: `python -m unittest tests.test_report -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/sei_insights/storage/report.py tests/test_report.py
git commit -m "feat: show andamento_apos_despacho in spreadsheet"
```
---

### Task 3: Add config constants and the two JSON config files

**Files:**
- Modify: `src/sei_insights/config/__init__.py`
- Create: `eventos.json`
- Create: `regras_andamento.json`
- Test: `tests/test_eventos.py` (schema smoke, created here)

- [ ] **Step 1: Write a small config smoke test**

Create `tests/test_eventos.py`:

```python
import json
import unittest
from pathlib import Path

from sei_insights.config import EVENTOS_JSON, REGRAS_ANDAMENTO_JSON


class ConfigFilesTest(unittest.TestCase):
    def test_eventos_json_tem_estrutura_esperada(self):
        data = json.loads(Path(EVENTOS_JSON).read_text(encoding="utf-8"))
        self.assertIn("limite_downloads", data)
        self.assertEqual(data["limite_downloads"], 2)
        self.assertIsInstance(data["series_ignoradas"], list)
        self.assertIsInstance(data["regras_arvore"], list)
        self.assertIsInstance(data["cumprimentos"], list)
        # regra conclusiva mínima
        tipos = {(r.get("campo"), r.get("pattern")) for r in data["regras_arvore"]}
        self.assertTrue(any("Termo de Encerramento" in (p or "") for _, p in tipos))

    def test_regras_andamento_json_tem_estrutura_esperada(self):
        data = json.loads(Path(REGRAS_ANDAMENTO_JSON).read_text(encoding="utf-8"))
        self.assertIn("regras", data)
        self.assertIsInstance(data["regras"], list)
```

- [ ] **Step 2: Run to confirm failure**

Run: `python -m unittest tests.test_eventos.ConfigFilesTest -v`
Expected: FAIL (constants/files missing).

- [ ] **Step 3: Add constants**

Edit `src/sei_insights/config/__init__.py`:

```python
from pathlib import Path

STATE_DIR = Path(".state")
DATABASE_PATH = STATE_DIR / "sei_insights.sqlite3"
REGRAS_JSON = Path("regras.json")
EVENTOS_JSON = Path("eventos.json")
REGRAS_ANDAMENTO_JSON = Path("regras_andamento.json")

DEFAULT_ORGAO = "MMulheres"
DEFAULT_UNIDADE = "MMULHERES-SE-SGA-CGATI-CTI"
DEFAULT_DIAS = 7
DEFAULT_MIN_DELAY = 2.0
DEFAULT_MAX_DELAY = 5.0
DEFAULT_SAIDA = "sei_insights.xlsx"

DEFAULT_TIMEOUT_MS = 90_000
```

- [ ] **Step 4: Create `eventos.json`**

Create `eventos.json` at repository root:

```json
{
  "limite_downloads": 2,
  "series_ignoradas": [
    "Extrato",
    "Anexo",
    "Anexos",
    "Certidão",
    "Certidao"
  ],
  "regras_arvore": [
    {
      "campo": "titulo",
      "pattern": "Termo de Encerramento",
      "andamento": "Termo de Encerramento ({data})"
    },
    {
      "campo": "titulo",
      "pattern": "Devolu[cç][aã]o|Retorno",
      "andamento": "Retorno/devolução recebida ({data})"
    },
    {
      "campo": "serie",
      "pattern": "^Despacho$",
      "somente_restrito": true,
      "andamento": "Novo despacho (restrito, não lido) ({data})"
    }
  ],
  "cumprimentos": [
    {
      "quando_situacao_anterior": "Aguardando retorno",
      "quando_andamento_contem": "Retorno/devolução recebida",
      "resultado": "cumprido: {andamento_base}"
    },
    {
      "quando_situacao_anterior": "Pendente de assinatura",
      "quando_ha_evento": true,
      "resultado": "cumprido: Assinatura concluída ({data})"
    }
  ]
}
```

- [ ] **Step 5: Create `regras_andamento.json`**

Create `regras_andamento.json` at repository root:

```json
{
  "regras": [
    {
      "pattern": "cumprid[oa]|atendid[oa]|provid[êe]ncia(?:s)?\\s+(?:adotad|realizad|tomad)|encaminhad[oa]\\s+conforme",
      "andamento": "Documento posterior indica cumprimento/providência ({data})"
    },
    {
      "pattern": "devolv(?:o|emos|e-se|ido)|encaminho\\s+de\\s+volta|retorno\\s+d[eo]s?\\s+autos",
      "andamento": "Retorno/devolução indicada no documento ({data})"
    },
    {
      "pattern": "assina(?:do|da|tura)|assino",
      "andamento": "Documento posterior com assinatura ({data})"
    }
  ]
}
```

- [ ] **Step 6: Run smoke test**

Run: `python -m unittest tests.test_eventos.ConfigFilesTest -v`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add src/sei_insights/config/__init__.py eventos.json regras_andamento.json tests/test_eventos.py
git commit -m "feat: add andamento config files"
```

---

### Task 4: Add `AndamentoEngine` for Nível 2 text rules

**Files:**
- Modify: `src/sei_insights/config/rules.py`
- Create: `tests/test_rules_andamento.py`

- [ ] **Step 1: Write failing tests**

Create `tests/test_rules_andamento.py`:

```python
import unittest

from sei_insights.config.rules import AndamentoEngine


class AndamentoEngineTest(unittest.TestCase):
    def setUp(self):
        self.engine = AndamentoEngine({
            "regras": [
                {"pattern": r"cumprid[oa]|provid[êe]ncia(?:s)?\s+adotad",
                 "andamento": "Documento posterior indica cumprimento/providência ({data})"},
                {"pattern": r"devolv(?:o|emos|ido)|retorno\s+d[eo]s?\s+autos",
                 "andamento": "Retorno/devolução indicada no documento ({data})"},
                {"pattern": r"(?P<acao>assina(?:do|da|tura))",
                 "andamento": "Documento posterior com {acao} ({data})"},
            ]
        })

    def test_casa_regra_por_texto(self):
        out = self.engine.classify("Providências adotadas conforme solicitado.",
                                   data="01/10/2026", serie="Ofício", titulo="Ofício 1")
        self.assertEqual(out, "Documento posterior indica cumprimento/providência (01/10/2026)")

    def test_backreference_nomeado_e_placeholders(self):
        out = self.engine.classify("Documento assinado eletronicamente.",
                                   data="02/10/2026", serie="Despacho", titulo="Despacho 2")
        self.assertEqual(out, "Documento posterior com assinado (02/10/2026)")

    def test_sem_match_retorna_vazio(self):
        out = self.engine.classify("Texto sem sinal conhecido.",
                                   data="03/10/2026", serie="Petição", titulo="Petição")
        self.assertEqual(out, "")

    def test_ignora_case_e_espacos(self):
        out = self.engine.classify("RETORNO   dos   autos",
                                   data="04/10/2026", serie="Ofício", titulo="Ofício")
        self.assertEqual(out, "Retorno/devolução indicada no documento (04/10/2026)")
```

- [ ] **Step 2: Run to confirm failure**

Run: `python -m unittest tests.test_rules_andamento -v`
Expected: FAIL (AndamentoEngine missing).

- [ ] **Step 3: Implement `AndamentoEngine`**

Append to `src/sei_insights/config/rules.py` (after `RulesEngine` class):

```python


class AndamentoEngine:
    """Motor determinístico para o Nível 2 (texto de documento posterior).

    Diferente do RulesEngine (que classifica despacho e extrai destinatário),
    aqui só importa responder "o que este documento indica" como string.
    """

    def __init__(self, config: Optional[dict] = None) -> None:
        self.config = config or {}
        self.rules = self.config.get("regras", [])

    @classmethod
    def from_file(cls, path: Path) -> "AndamentoEngine":
        with path.open(encoding="utf-8") as fh:
            return cls(json.load(fh))

    def classify(
        self,
        text: str,
        *,
        data: str = "",
        serie: str = "",
        titulo: str = "",
    ) -> str:
        normalized = re.sub(r"\s+", " ", text or "").strip()
        for rule in self.rules:
            pattern = rule.get("pattern")
            if not pattern:
                continue
            m = re.search(pattern, normalized, re.IGNORECASE)
            if not m:
                continue
            template = rule.get("andamento", "")
            try:
                rendered = m.expand(template)
            except (re.error, IndexError):
                rendered = template
            return (
                rendered.replace("{data}", data or "(sem data)")
                .replace("{serie}", serie or "Documento")
                .replace("{titulo}", titulo or serie or "Documento")
            )
        return ""
```

- [ ] **Step 4: Run tests**

Run: `python -m unittest tests.test_rules_andamento -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/sei_insights/config/rules.py tests/test_rules_andamento.py
git commit -m "feat: add andamento text rules engine"
```
---

### Task 5: Implement janela pós-despacho (Níveis 1-3)

**Files:**
- Create: `src/sei_insights/documents/janela.py`
- Create: `tests/test_janela.py`

- [ ] **Step 1: Write failing janela tests**

Create `tests/test_janela.py`:

```python
import unittest

from sei_insights.config.rules import AndamentoEngine
from sei_insights.documents.janela import (
    assinatura_janela,
    detectar_andamento_apos_despacho,
    documentos_apos_despacho,
)
from sei_insights.documents.tree import DocNode


def node(serie, numero, data, posicao, selecionavel=True, titulo=None):
    return DocNode(
        serie=serie,
        numero=numero,
        data=data,
        posicao=posicao,
        selecionavel=selecionavel,
        titulo=titulo or f"{serie} {numero} - {data}",
    )


EVENTOS = {
    "limite_downloads": 2,
    "series_ignoradas": ["Extrato", "Anexo"],
    "regras_arvore": [
        {"campo": "titulo", "pattern": "Termo de Encerramento",
         "andamento": "Termo de Encerramento ({data})"},
        {"campo": "titulo", "pattern": "Devolu[cç][aã]o|Retorno",
         "andamento": "Retorno/devolução recebida ({data})"},
        {"campo": "serie", "pattern": "^Despacho$", "somente_restrito": True,
         "andamento": "Novo despacho (restrito, não lido) ({data})"},
    ],
    "cumprimentos": [
        {"quando_situacao_anterior": "Aguardando retorno",
         "quando_andamento_contem": "Retorno/devolução recebida",
         "resultado": "cumprido: {andamento_base}"},
        {"quando_situacao_anterior": "Pendente de assinatura",
         "quando_ha_evento": True,
         "resultado": "cumprido: Assinatura concluída ({data})"},
    ],
}

ANDAMENTO_RULES = AndamentoEngine({"regras": []})


class JanelaTest(unittest.TestCase):
    def test_janela_usa_posicao_com_desempate_por_data(self):
        lido = node("Despacho", "10", "30/06/2026", 1)
        nodes = [
            lido,
            node("Despacho", "11", "05/07/2026", 2),
            node("Ofício", "12", "01/06/2026", 0),  # antes por posição
        ]
        janela = documentos_apos_despacho(nodes, lido)
        self.assertEqual([n.numero for n in janela], ["11"])

    def test_janela_inclui_restrito_posterior_quando_lido_foi_anterior(self):
        lido = node("Despacho", "10", "10/09/2026", 1)
        restrito = node("Despacho", "", "15/09/2026", 2, selecionavel=False,
                        titulo="Despacho - 15/09/2026")
        janela = documentos_apos_despacho([lido, restrito], lido)
        self.assertEqual(janela, [restrito])

    def test_assinatura_muda_com_novo_no_e_nao_muda_sem_mudanca(self):
        a = [node("Despacho", "10", "10/09/2026", 1), node("Ofício", "11", "11/09/2026", 2)]
        b = [node("Despacho", "10", "10/09/2026", 1), node("Ofício", "11", "11/09/2026", 2)]
        c = [node("Despacho", "10", "10/09/2026", 1), node("Ofício", "11", "11/09/2026", 2),
             node("Petição", "12", "12/09/2026", 3)]
        self.assertEqual(assinatura_janela(a), assinatura_janela(b))
        self.assertNotEqual(assinatura_janela(a), assinatura_janela(c))

    def test_nivel1_termo_de_encerramento_na_janela(self):
        lido = node("Despacho", "10", "10/09/2026", 1)
        termo = node("Termo", "20", "01/10/2026", 2,
                     titulo="Termo de Encerramento de Processo Eletrônico 20 - 01/10/2026")
        out = detectar_andamento_apos_despacho(
            [lido, termo], lido, prev=None, eventos=EVENTOS,
            andamento_engine=ANDAMENTO_RULES, client=None, process_number="1",
        )
        self.assertEqual(out, "Termo de Encerramento (01/10/2026)")

    def test_nivel1_restrito_vence_generico_mais_antigo(self):
        lido = node("Despacho", "10", "10/09/2026", 1)
        oficio = node("Ofício", "11", "11/09/2026", 2)
        restrito = node("Despacho", "", "12/09/2026", 3, selecionavel=False,
                        titulo="Despacho - 12/09/2026")
        out = detectar_andamento_apos_despacho(
            [lido, oficio, restrito], lido, prev=None, eventos=EVENTOS,
            andamento_engine=ANDAMENTO_RULES, client=None, process_number="1",
        )
        self.assertEqual(out, "Novo despacho (restrito, não lido) (12/09/2026)")

    def test_sem_evento_retorna_vazio(self):
        lido = node("Despacho", "10", "10/09/2026", 1)
        out = detectar_andamento_apos_despacho(
            [lido], lido, prev=None, eventos=EVENTOS,
            andamento_engine=ANDAMENTO_RULES, client=None, process_number="1",
        )
        self.assertEqual(out, "")

    def test_nivel3_cumprimento_prefixa_retorno(self):
        lido = node("Despacho", "10", "10/09/2026", 1)
        retorno = node("Documento", "11", "01/10/2026", 2,
                       titulo="Devolução do processo 11 - 01/10/2026")
        prev = type("Prev", (), {"situacao": "Aguardando retorno de CTI"})()
        out = detectar_andamento_apos_despacho(
            [lido, retorno], lido, prev=prev, eventos=EVENTOS,
            andamento_engine=ANDAMENTO_RULES, client=None, process_number="1",
        )
        self.assertEqual(out, "cumprido: Retorno/devolução recebida (01/10/2026)")

    def test_nivel3_assinatura_refraseia_documento_novo(self):
        lido = node("Despacho", "10", "10/09/2026", 1)
        doc = node("Ofício", "11", "01/10/2026", 2)
        prev = type("Prev", (), {"situacao": "Pendente de assinatura"})()
        # Nível 2 não roda (client None) e não há regra de texto; fallback vira Documento novo
        out = detectar_andamento_apos_despacho(
            [lido, doc], lido, prev=prev, eventos=EVENTOS,
            andamento_engine=ANDAMENTO_RULES, client=None, process_number="1",
        )
        self.assertEqual(out, "cumprido: Assinatura concluída (01/10/2026)")

    def test_fallback_documento_novo_apos_nivel2(self):
        lido = node("Despacho", "10", "10/09/2026", 1)
        doc = node("Ofício", "11", "01/10/2026", 2)
        out = detectar_andamento_apos_despacho(
            [lido, doc], lido, prev=None, eventos=EVENTOS,
            andamento_engine=ANDAMENTO_RULES, client=None, process_number="1",
        )
        self.assertEqual(out, "Documento novo: Ofício (01/10/2026)")
```

- [ ] **Step 2: Run to confirm failure**

Run: `python -m unittest tests.test_janela -v`
Expected: FAIL (module missing).

- [ ] **Step 3: Implement `janela.py`**

Create `src/sei_insights/documents/janela.py`:

```python
from __future__ import annotations

import logging
import re
from typing import Optional

from sei_insights.config.rules import AndamentoEngine
from sei_insights.documents.text_ing import extract_text_from_pdf
from sei_insights.documents.tree import DocNode, _data_ordem

log = logging.getLogger("sei-insights")


def assinatura_janela(nodes: list[DocNode]) -> str:
    """Assinatura estável da árvore: última linha por posicao."""
    if not nodes:
        return ""
    ultimo = max(nodes, key=lambda n: n.posicao)
    return f"{ultimo.posicao}:{ultimo.data}"


def _depois_do_lido(node: DocNode, lido: DocNode) -> bool:
    if node.posicao > lido.posicao:
        return True
    if node.posicao < lido.posicao:
        return False
    # mesma posição não deveria ocorrer; desempata por data
    if node.data and lido.data:
        return _data_ordem(node.data) > _data_ordem(lido.data)
    return False


def documentos_apos_despacho(nodes: list[DocNode], despacho_lido: DocNode) -> list[DocNode]:
    """Nós posteriores ao despacho REALMENTE lido (posição primária, data desempate)."""
    janela: list[DocNode] = []
    for node in nodes:
        if node is despacho_lido:
            continue
        if node.posicao > despacho_lido.posicao:
            janela.append(node)
            continue
        if node.posicao == despacho_lido.posicao and node.data and despacho_lido.data:
            if _data_ordem(node.data) > _data_ordem(despacho_lido.data):
                janela.append(node)
            continue
        # sem posição maior: só entra por data se posição for igual? não.
        # Nó sem posição maior fica fora; nó sem data legível entra só por posição.
    # Caso sem data legível no nó: a regra acima já cobre (só por posição).
    return janela


def _ordenar_recentes(nodes: list[DocNode]) -> list[DocNode]:
    return sorted(nodes, key=lambda n: (_data_ordem(n.data or ""), n.posicao), reverse=True)


def _campo_node(node: DocNode, campo: str) -> str:
    if campo == "titulo":
        return node.titulo or node.serie
    if campo == "serie":
        return node.serie
    if campo == "data":
        return node.data
    return node.titulo or ""


def _aplicar_template(template: str, node: DocNode, andamento_base: str = "") -> str:
    return (
        template.replace("{data}", node.data or "(sem data)")
        .replace("{serie}", node.serie or "Documento")
        .replace("{titulo}", node.titulo or node.serie or "Documento")
        .replace("{andamento_base}", andamento_base)
    )


def _nivel1(janela: list[DocNode], eventos: dict) -> str:
    regras = eventos.get("regras_arvore", [])
    for node in _ordenar_recentes(janela):
        for regra in regras:
            pattern = regra.get("pattern", "")
            campo = regra.get("campo", "titulo")
            if not pattern:
                continue
            alvo = _campo_node(node, campo)
            if not re.search(pattern, alvo, re.IGNORECASE):
                continue
            if regra.get("somente_restrito") and node.selecionavel:
                continue
            return _aplicar_template(regra.get("andamento", ""), node)
    return ""


def _serie_ignorada(node: DocNode, ignoradas: set[str]) -> bool:
    return (node.serie or "").casefold() in ignoradas


def _nivel2(
    janela: list[DocNode],
    *,
    eventos: dict,
    andamento_engine: AndamentoEngine,
    client,
    process_number: str,
) -> str:
    limite = int(eventos.get("limite_downloads", 2))
    ignoradas = {s.casefold() for s in eventos.get("series_ignoradas", [])}
    baixados = 0
    falha_no_mais_recente = False
    texto_mais_recente = False
    mais_recente = _ordenar_recentes(janela)[0] if janela else None

    for node in _ordenar_recentes(janela):
        if baixados >= limite:
            break
        if not node.selecionavel:
            continue
        if _serie_ignorada(node, ignoradas):
            continue
        if not node.numero:
            continue
        if client is None:
            continue
        baixados += 1
        try:
            # rate limit: respeita o mesmo limitador do cliente
            if getattr(client, "rate_limiter", None) is not None:
                client.rate_limiter.wait()
            result = client.download_despacho(process_number, node.numero, node.serie)
        except Exception as exc:
            log.warning(
                "Falha ao baixar documento posterior %s (%s): %s",
                node.numero, node.serie, exc,
            )
            if node is mais_recente:
                falha_no_mais_recente = True
            continue
        if result is None:
            if node is mais_recente:
                falha_no_mais_recente = True
            continue
        path, _, _ = result
        text = extract_text_from_pdf(path)
        if not text:
            # texto não extraível: tenta próximo candidato; registra se foi o mais recente
            if node is mais_recente:
                texto_mais_recente = True
            continue
        achado = andamento_engine.classify(text, data=node.data, serie=node.serie, titulo=node.titulo)
        if achado:
            return achado

    # nada decidiu no Nível 2
    return _fallback(janela, leitura_falhou=falha_no_mais_recente and not texto_mais_recente, texto_nao_lido=texto_mais_recente)


def _fallback(janela: list[DocNode], *, leitura_falhou: bool, texto_nao_lido: bool) -> str:
    if not janela:
        return ""
    node = _ordenar_recentes(janela)[0]
    sufixo = ""
    if texto_nao_lido:
        sufixo = " (texto não lido)"
    elif leitura_falhou:
        sufixo = " (leitura falhou)"
    elif not node.selecionavel:
        sufixo = " (restrito)"
    return f"Documento novo: {node.serie or 'Documento'} ({node.data or '(sem data)'}){sufixo}"


def _nivel3(base: str, janela: list[DocNode], prev, eventos: dict) -> str:
    if not base or prev is None:
        return base
    situacao_antiga = getattr(prev, "situacao", "") or ""
    if not situacao_antiga:
        return base
    for regra in eventos.get("cumprimentos", []):
        padrao = regra.get("quando_situacao_anterior")
        if not padrao or not re.search(padrao, situacao_antiga, re.IGNORECASE):
            continue
        contem = regra.get("quando_andamento_contem")
        if contem and not re.search(contem, base, re.IGNORECASE):
            continue
        if regra.get("quando_ha_evento") and not janela:
            continue
        # Se nem contem nem quando_ha_evento foram especificados, não aplica.
        if not contem and not regra.get("quando_ha_evento"):
            continue
        node = _ordenar_recentes(janela)[0] if janela else None
        data = node.data if node else ""
        serie = node.serie if node else ""
        titulo = node.titulo if node else ""
        resultado = regra.get("resultado", "cumprido: {andamento_base}")
        return (
            resultado.replace("{andamento_base}", base)
            .replace("{data}", data or "(sem data)")
            .replace("{serie}", serie or "Documento")
            .replace("{titulo}", titulo or serie or "Documento")
        )
    return base


def detectar_andamento_apos_despacho(
    nodes: list[DocNode],
    despacho_lido: DocNode,
    *,
    prev,
    eventos: dict,
    andamento_engine: AndamentoEngine,
    client,
    process_number: str,
) -> str:
    """Calcula a coluna andamento_apos_despacho (determinístico)."""
    try:
        janela = documentos_apos_despacho(nodes, despacho_lido)
        if not janela:
            return ""

        base = _nivel1(janela, eventos)
        if not base:
            # Nível 2 só quando Nível 1 não decidiu (spec)
            base = _nivel2(
                janela,
                eventos=eventos,
                andamento_engine=andamento_engine,
                client=client,
                process_number=process_number,
            )

        return _nivel3(base, janela, prev, eventos)
    except Exception as exc:
        log.warning("Falha ao calcular andamento_apos_despacho: %s", exc)
        return ""
```

- [ ] **Step 4: Run tests**

Run: `python -m unittest tests.test_janela -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/sei_insights/documents/janela.py tests/test_janela.py
git commit -m "feat: detect andamento after despacho"
```

**Notes for implementer:**
- The Nível 2 path only runs when Nível 1 did not decide (spec). Generic docs therefore fall to Nível 2 and, if unreadable/no match, to the fallback after Nível 2.
- The fallback labels restricted/failed/unreadable per spec 2.3.4. If a selectable generic doc existed but no download was attempted because client is None (cache/testing guard), it falls back to `Documento novo: <série> (data)` with no suffix.
- The Nível 3 whitelist is explicit: a rule must define `quando_andamento_contem` or `quando_ha_evento`.
---

### Task 6: Generalize `download_despacho` for any selectable document

**Files:**
- Modify: `src/sei_insights/clients/sei_client.py`
- Test: `tests/test_cli.py` (fake-client based integration already exercises download_despacho path; add no new Playwright test)

- [ ] **Step 1: Update anchor JS to locate by checkbox number (not by "despacho" text)**

In `src/sei_insights/clients/sei_client.py`, replace `_DESPACHO_ROW_JS` and the location/mark logic in `download_despacho`.

Replace the `_DESPACHO_ROW_JS` constant with:

```python
    _DESPACHO_ROW_JS = """
        (numero) => {
            const box = document.querySelector(
                '#tblDocumentos input[type="checkbox"][value="' + numero + '"]'
            );
            if (!box) {
                return null;
            }
            const row = box.closest('tr') || box.parentElement;
            const anchor = row ? row.querySelector(
                "a[onclick*='md_pesq_documento_consulta_externa.php']"
            ) : null;
            return {
                title: anchor ? (anchor.title || anchor.getAttribute('alt') || '') : '',
                numero: numero,
                onclick: anchor ? (anchor.getAttribute('onclick') || '') : '',
            };
        }
    """
```

- [ ] **Step 2: Add rate limiter wait and use the generalized anchor**

In `download_despacho`, before step 1/table wait (or before the modal flow) add:

```python
        # Respeita o rate limiter também no fluxo modal (antes de cada download).
        self.rate_limiter.wait()
```

And change step 2 from:

```python
        # 2. Localiza o ǧltimo Despacho na tabela.
        selected = self.page.evaluate(self._DESPACHO_ROW_JS)

        if not selected:
            self.save_debug("despacho_sem_link_publico")
            logger.warning(
                "Nenhum Despacho encontrado em #tblDocumentos (%s).", numero,
            )
            return None
```

to:

```python
        # 2. Localiza a âncora pelo número do checkbox alvo (válido para qualquer série).
        selected = self.page.evaluate(self._DESPACHO_ROW_JS, numero)

        if not selected:
            self.save_debug("despacho_sem_link_publico")
            logger.warning(
                "Documento %s não encontrado/selecionável em #tblDocumentos.", numero,
            )
            return None
```

- [ ] **Step 3: Run existing client/cli tests (regression)**

Run: `python -m unittest tests.test_cli tests.test_tree -v`
Expected: PASS.

- [ ] **Step 4: Commit**

```bash
git add src/sei_insights/clients/sei_client.py
git commit -m "fix: generalize despacho download for window documents"
```

---

### Task 7: Wire andamento into CLI/cache and cover with tests

**Files:**
- Modify: `src/sei_insights/cli.py`
- Modify: `tests/test_cli.py`

- [ ] **Step 1: Add/adjust CLI tests**

In `tests/test_cli.py`, make these changes.

1. Update `row()` helper to accept andamento:

```python
def row(numero: str, situacao: str = "Na CTI", hash_: str = "h", andamento: str = "") -> ProcessRow:
    return ProcessRow(
        numero=numero, data_execucao="2026-09-21 10:00:00",
        data_ultimo_despacho="15/09/2026",
        situacao=situacao, destino="", acao_esperada="", pendencia_curta="",
        link_process="u", status_coleta="concluído", hash_ultimo_despacho=hash_,
        andamento_apos_despacho=andamento,
    )
```

2. Add imports at top:

```python
from sei_insights.config.rules import AndamentoEngine
from sei_insights.documents.janela import assinatura_janela
```

3. Update FakeClient to support generic download on window docs (already supports by numero) — no change needed.

4. Change cache-hit assertions in existing tests to include andamento propagation where relevant by adding this new test:

```python
    def test_cache_hit_preserva_andamento(self):
        calls = []

        def analyze(p, prev, force, now):
            calls.append(p.number)
            return row(p.number, "Cache", prev.hash_ultimo_despacho if prev else "h", "andamento antigo")

        previous = {"001": row("001", "Guardada", "h", "andamento antigo")}
        rows, novos = build_rows(previous, [pr("001")], analyze, False, now_str())
        self.assertEqual(calls, ["001"])
        self.assertEqual(rows[0].andamento_apos_despacho, "andamento antigo")
        self.assertEqual(novos, [])
```

5. Add a janela/andamento test in `AnalyzePipelineTest` (or a new test class):

```python
class AndamentoPosDespachoTest(unittest.TestCase):
    NOW = "2026-09-22 10:00:00"

    def setUp(self):
        self.rules = rules_deterministicas()
        self.andamento = AndamentoEngine({"regras": []})
        self.eventos = {
            "limite_downloads": 2,
            "series_ignoradas": [],
            "regras_arvore": [
                {"campo": "titulo", "pattern": "Devolu[cç][aã]o|Retorno",
                 "andamento": "Retorno/devolução recebida ({data})"},
            ],
            "cumprimentos": [],
        }
        self.p = pr("21260.003436/2026-15")

    def test_detecta_retorno_na_janela(self):
        html = """
        <div class="infraArvore"><ul>
          <li><input type="checkbox" value="100003"><span class="infraLabel">Despacho 100003 - 15/09/2026</span></li>
          <li><input type="checkbox" value="100010"><span class="infraLabel">Devolução 100010 - 01/10/2026</span></li>
        </ul></div>
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient(html=html, docs=docs_correlacionados(),
                                pdf_path=temp_pdf(tmp, "d.pdf", PDF_WITH_TEXT_B64),
                                despacho_link=True)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules,
                                self.eventos, self.andamento)
        self.assertEqual(r.situacao, "SCIENTIA CIENCIA")
        self.assertEqual(r.andamento_apos_despacho, "Retorno/devolução recebida (01/10/2026)")

    def test_sem_evento_posterior_coluna_vazia(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient(html=TREE_WITH_DESPACHO, docs=docs_correlacionados(),
                                pdf_path=temp_pdf(tmp, "d.pdf", PDF_WITH_TEXT_B64),
                                despacho_link=True)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules,
                                self.eventos, self.andamento)
        self.assertEqual(r.andamento_apos_despacho, "")

    def test_erro_no_download_da_janela_nao_quebra_linha(self):
        html = """
        <div class="infraArvore"><ul>
          <li><input type="checkbox" value="100003"><span class="infraLabel">Despacho 100003 - 15/09/2026</span></li>
          <li><input type="checkbox" value="100010"><span class="infraLabel">Ofício 100010 - 01/10/2026</span></li>
        </ul></div>
        """

        class FalhaJanelaClient(FakeClient):
            def download_despacho(self, process_number, numero, serie):
                if numero == "100010":
                    raise RuntimeError("boom janela")
                return super().download_despacho(process_number, numero, serie)

        with tempfile.TemporaryDirectory() as tmp:
            client = FalhaJanelaClient(html=html, docs=docs_correlacionados(),
                                       pdf_path=temp_pdf(tmp, "d.pdf", PDF_WITH_TEXT_B64),
                                       despacho_link=True)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules,
                                self.eventos, self.andamento)
        self.assertEqual(r.situacao, "SCIENTIA CIENCIA")
        self.assertIn("Documento novo: Ofício (01/10/2026)", r.andamento_apos_despacho)
```

Note: this requires updating the `analyze_process` call signature in this test and in existing tests that call it directly. Add defaulted params to `analyze_process` to keep backward compatibility (`eventos=None, andamento_engine=None`).

- [ ] **Step 2: Run to see failures**

Run: `python -m unittest tests.test_cli -v`
Expected: FAIL (signature/wiring missing).

- [ ] **Step 3: Implement CLI wiring**

Edit `src/sei_insights/cli.py`.

Add imports:

```python
import json
from sei_insights.config import (
    STATE_DIR, DATABASE_PATH, REGRAS_JSON, EVENTOS_JSON, REGRAS_ANDAMENTO_JSON,
    DEFAULT_ORGAO, DEFAULT_UNIDADE,
    DEFAULT_DIAS, DEFAULT_MIN_DELAY, DEFAULT_MAX_DELAY, DEFAULT_SAIDA,
    DEFAULT_TIMEOUT_MS,
)
from sei_insights.config.rules import AndamentoEngine, RulesEngine
from sei_insights.documents.janela import assinatura_janela, detectar_andamento_apos_despacho
```

Update `AnalyzeCallable` remains the same (it passes through build_rows).

Update cache-hit row construction in `build_rows` to copy `andamento_apos_despacho`:

```python
                    row = ProcessRow(
                        numero=p.number, data_execucao=now,
                        data_ultimo_despacho=prev.data_ultimo_despacho,
                        situacao=prev.situacao, destino=prev.destino, acao_esperada=prev.acao_esperada,
                        pendencia_curta=prev.pendencia_curta, link_process=p.url,
                        status_coleta="concluído (cache)", hash_ultimo_despacho=prev.hash_ultimo_despacho,
                        andamento_apos_despacho=prev.andamento_apos_despacho,
                    )
```

Update both error rows in `build_rows` to include `andamento_apos_despacho=""`.

Change `analyze_process` signature to:

```python
def analyze_process(
    client: SeiClient,
    p: ProcessResult,
    prev: Optional[ProcessRow],
    force: bool,
    now: str,
    rules: RulesEngine,
    eventos: Optional[dict] = None,
    andamento_engine: Optional[AndamentoEngine] = None,
) -> ProcessRow:
```

Inside `analyze_process`:

- After `nodes = parse_tree(html)` keep special-case encerrado as-is but add `andamento_apos_despacho=""` to returned rows.
- For sem-despacho and sem-lido-publico returns add `andamento_apos_despacho=""`.
- Compute signature:

```python
    mais_recente = candidatos[0]
    sig = assinatura_janela(nodes)
    identificador = f"{mais_recente.numero or 'restrito'}|{mais_recente.data}|{sig}"
    novo_hash = despacho_hash(identificador)
```

- On cache hit copy `andamento_apos_despacho=prev.andamento_apos_despacho`.
- After `lido` is found (and after warning block), compute andamento:

```python
    andamento_apos_despacho = ""
    if eventos is not None and andamento_engine is not None:
        andamento_apos_despacho = detectar_andamento_apos_despacho(
            nodes, lido, prev=prev, eventos=eventos,
            andamento_engine=andamento_engine, client=client, process_number=p.number,
        )
```

- Include `andamento_apos_despacho=andamento_apos_despacho` in the final returned `ProcessRow` (including texto-não-extraível path, since it returns the same row structure).

In `main()`, load configs once:

```python
        rules = RulesEngine.from_file(REGRAS_JSON)
        eventos = json.loads(Path(EVENTOS_JSON).read_text(encoding="utf-8")) if Path(EVENTOS_JSON).exists() else {"regras_arvore": [], "cumprimentos": [], "series_ignoradas": [], "limite_downloads": 2}
        andamento_engine = AndamentoEngine.from_file(REGRAS_ANDAMENTO_JSON) if Path(REGRAS_ANDAMENTO_JSON).exists() else AndamentoEngine({})
```

And pass them in the analyzer closure:

```python
                def analyze(p: ProcessResult, prev: Optional[ProcessRow],
                            force: bool, now: str) -> ProcessRow:
                    return analyze_process(client, p, prev, force, now, rules, eventos, andamento_engine)
```

- [ ] **Step 4: Run tests**

Run: `python -m unittest tests.test_cli -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/sei_insights/cli.py tests/test_cli.py
git commit -m "feat: wire andamento_apos_despacho into analysis pipeline"
```

---

### Task 8: Add eventos behavior tests and regression coverage

**Files:**
- Modify: `tests/test_eventos.py`
- Modify: `tests/test_tree.py` (no behavior change expected)

- [ ] **Step 1: Add rule-behavior tests for eventos.json**

Append to `tests/test_eventos.py`:

```python
from sei_insights.config.rules import AndamentoEngine
from sei_insights.documents.janela import detectar_andamento_apos_despacho
from sei_insights.documents.tree import DocNode


def node(serie, numero, data, posicao, selecionavel=True, titulo=None):
    return DocNode(serie=serie, numero=numero, data=data, posicao=posicao,
                   selecionavel=selecionavel, titulo=titulo or f"{serie} {numero} - {data}")


class EventosRulesTest(unittest.TestCase):
    def setUp(self):
        self.eventos = json.loads(Path(EVENTOS_JSON).read_text(encoding="utf-8"))
        self.engine = AndamentoEngine({"regras": []})

    def test_termo_de_encerramento_na_janela(self):
        lido = node("Despacho", "1", "10/09/2026", 1)
        termo = node("Termo", "2", "01/10/2026", 2,
                     titulo="Termo de Encerramento de Processo Eletrônico 2")
        out = detectar_andamento_apos_despacho([lido, termo], lido, prev=None,
                                               eventos=self.eventos,
                                               andamento_engine=self.engine,
                                               client=None, process_number="p")
        self.assertEqual(out, "Termo de Encerramento (01/10/2026)")

    def test_despacho_restrito_posterior(self):
        lido = node("Despacho", "1", "10/09/2026", 1)
        restrito = node("Despacho", "", "15/09/2026", 2, selecionavel=False,
                        titulo="Despacho - 15/09/2026")
        out = detectar_andamento_apos_despacho([lido, restrito], lido, prev=None,
                                               eventos=self.eventos,
                                               andamento_engine=self.engine,
                                               client=None, process_number="p")
        self.assertEqual(out, "Novo despacho (restrito, não lido) (15/09/2026)")
```

- [ ] **Step 2: Run tests**

Run: `python -m unittest tests.test_eventos tests.test_janela tests.test_rules_andamento -v`
Expected: PASS.

- [ ] **Step 3: Commit**

```bash
git add tests/test_eventos.py
git commit -m "test: cover andamento event rules"
```

---

### Task 9: Update docs and run full verification

**Files:**
- Modify: `docs/como-funciona.md`
- Modify: `docs/regras.md`
- Modify: `README.md`

- [ ] **Step 1: Update docs**

Add to `README.md` (planilha section) a bullet mentioning `andamento_apos_despacho` as the post-despacho event column (empty when no event is detected).

Add to `docs/como-funciona.md`:
- diagram step: after classifying the last despacho, compute post-despacho window and fill `andamento_apos_despacho`.
- section "Andamento após o despacho" describing Nível 1 (tree), Nível 2 (≤2 downloads), Nível 3 (delta), empty when no event.

Add to `docs/regras.md`:
- `eventos.json` (Nível 1 / `cumprimentos` / `series_ignoradas` / `limite_downloads`)
- `regras_andamento.json` (Nível 2)
- new column semantics.

- [ ] **Step 2: Run full test suite**

Run: `python -m unittest discover -s tests -p "test_*.py" -v`
Expected: PASS (all existing + new tests).

- [ ] **Step 3: Sanity check config files parse**

Run: `python -c "import json; json.load(open('eventos.json',encoding='utf-8')); json.load(open('regras_andamento.json',encoding='utf-8')); print('ok')"`
Expected: `ok`.

- [ ] **Step 4: Commit**

```bash
git add docs/como-funciona.md docs/regras.md README.md
git commit -m "docs: document andamento_apos_despacho"
```

---

## Self-Review

**Spec coverage:** window/signature (Task 5/7) ✓; Nível 1 conclusivo rules (Task 3/5/8) ✓; Nível 2 limited downloads + fallback (Task 5/6/7) ✓; Nível 3 delta with whitelist (Task 3/5) ✓; new column in model/report/store (Task 1/2) ✓; additive migration preserving snapshot (Task 1) ✓; cache hash includes window signature (Task 7) ✓; special routes empty (Task 7) ✓; rate limiter and generalized anchor (Task 6) ✓; docs (Task 9) ✓.

**Placeholder scan:** no TBD/TODO/"similar to task"/missing code blocks in implementation steps.

**Type consistency:** `andamento_apos_despacho` is last dataclass field but present in FIELDS after `situacao`; all constructors use kwargs; `detectar_andamento_apos_despacho(nodes, despacho_lido, *, prev, eventos, andamento_engine, client, process_number)` matches call sites; `AndamentoEngine.classify(text, *, data, serie, titulo)` matches janela usage.

**Review focus / likely real-world misses:**
- A window event with no parseable date should not crash ordering — handled by `_data_ordem` fallback and "(sem data)" rendering.
- Restricted posterior despacho (selecionavel=False, no number) must not trigger download — Nível 1 handles restricted despacho; Nível 2 skips non-selecionavel.
- Download failure in window must not fail the whole process row — per-doc try/except in Nível 2 and whole-step try/except in detector.
- First upgrade run reprocesses all due hash format change (documented; expected).

Plan complete and saved to `docs/superpowers/plans/2026-10-06-andamento-apos-despacho-plan.md`. 


