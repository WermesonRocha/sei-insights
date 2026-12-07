import base64
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from sei_insights.cli import (_date_window, analyze_process, build_rows,
                              log_discovered, log_summary, now_str,
                              parse_arguments)
from sei_insights.clients.sei_client import ProcessResult, PublicDocument
from sei_insights.config.rules import AndamentoEngine, RulesEngine
from sei_insights.documents.janela import assinatura_janela
from sei_insights.storage.mirror import ProcessRow, despacho_hash


def row(numero: str, situacao: str = "Na CTI", hash_: str = "h", andamento: str = "") -> ProcessRow:
    return ProcessRow(
        numero=numero, data_execucao="2026-09-21 10:00:00",
        data_ultimo_despacho="15/09/2026",
        situacao=situacao, destino="", acao_esperada="", pendencia_curta="",
        link_process="u", status_coleta="concluído", hash_ultimo_despacho=hash_,
        andamento_apos_despacho=andamento,
    )


def pr(numero: str) -> ProcessResult:
    return ProcessResult(number=numero, url=f"url/{numero}", title="t")


class BuildRowsTest(unittest.TestCase):
    def test_sem_cache_analisa_tudo(self):
        def analyze(p, prev, force, now):
            return row(p.number, "Nova análise", "h1")
        rows, novos = build_rows({}, [pr("001"), pr("002")], analyze, False, "2026-09-22 10:00:00")
        self.assertEqual([r.numero for r in rows], ["001", "002"])
        self.assertEqual([r.numero for r in novos], ["001", "002"])
        self.assertEqual(rows[0].situacao, "Nova análise")

    def test_com_cache_nao_reanalisa(self):
        """Se hash não mudou, analyze é chamado mas dados do cache são preservados."""
        calls = []
        def analyze(p, prev, force, now):
            calls.append(p.number)
            return row(p.number, "Cache", prev.hash_ultimo_despacho if prev else "h")
        previous = {"001": row("001", "Guardada", "h")}
        rows, novos = build_rows(previous, [pr("001")], analyze, False, now_str())
        self.assertEqual(calls, ["001"])  # analyze chamado para obter hash
        self.assertEqual(rows[0].situacao, "Guardada")  # mas situação do cache preservada
        self.assertEqual(rows[0].data_ultimo_despacho, "15/09/2026")  # dados do cache preservados
        self.assertEqual(novos, [])

    def test_force_reanalisa_mesmo_com_cache(self):
        calls = []
        def analyze(p, prev, force, now):
            calls.append(p.number)
            return row(p.number, "Nova", "h2")
        rows, _ = build_rows({"001": row("001", "Velha", "h")},
                             [pr("001")], analyze, True, now_str())
        self.assertEqual(calls, ["001"])
        self.assertEqual(rows[0].situacao, "Nova")

    def test_hash_mudou_reanalisa(self):
        """Se hash do último despacho mudou (novo despacho), deve re-analisar."""
        calls = []
        def analyze(p, prev, force, now):
            calls.append(p.number)
            return row(p.number, "Novo despacho", "h_novo")
        previous = {"001": row("001", "Antigo", "h_antigo")}
        rows, novos = build_rows(previous, [pr("001")], analyze, False, now_str())
        self.assertEqual(calls, ["001"])
        self.assertEqual(rows[0].situacao, "Novo despacho")
        self.assertEqual(rows[0].hash_ultimo_despacho, "h_novo")
        self.assertEqual(novos, [])  # não é novo processo, só atualizado

    def test_hash_igual_usa_cache(self):
        """Se hash do último despacho não mudou, usa cache (preserva dados originais)."""
        calls = []
        def analyze(p, prev, force, now):
            calls.append(p.number)
            return row(p.number, "Não deveria ser usado", "h_mesmo")
        previous = {"001": row("001", "Cache", "h_mesmo")}
        rows, novos = build_rows(previous, [pr("001")], analyze, False, now_str())
        self.assertEqual(calls, ["001"])  # analyze chamado para obter hash
        self.assertEqual(rows[0].situacao, "Cache")  # mas situação do cache preservada
        self.assertEqual(rows[0].data_ultimo_despacho, "15/09/2026")  # dados originais preservados
        self.assertEqual(novos, [])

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

    def test_erro_vira_linha_nao_bloqueia(self):
        def analyze(p, prev, force, now):
            raise RuntimeError("boom")
        rows, novos = build_rows({}, [pr("001"), pr("002")], analyze, False, now_str())
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0].status_coleta.startswith("erro:"))
        self.assertEqual(rows[0].situacao, "Erro / retry")
        self.assertEqual(novos, rows)

    def test_cache_por_url_quando_numero_da_busca_mudou(self):
        """Processo descoberto nesta execução por nº de documento ainda acha
        o cache da execução anterior, que usava o nº canônico (chave: URL)."""
        target = "url/21260.002715/2026-53"
        prev_row = row("21260.002715/2026-53", "Guardada", "h")
        prev_row.link_process = target
        previous = {"21260.002715/2026-53": prev_row}
        found = [ProcessResult(number="64534686", url=target, title="t")]
        calls = []
        def analyze(p, prev, force, now):
            # Simula analyze_process: open_process canoniza o nº via cabeçalho.
            calls.append(p.number)
            p.number = "21260.002715/2026-53"
            return row(p.number, "Cache", prev.hash_ultimo_despacho if prev else "h")
        rows, novos = build_rows(previous, found, analyze, False, now_str())
        self.assertEqual(calls, ["64534686"])
        self.assertEqual(rows[0].numero, "21260.002715/2026-53")
        self.assertEqual(rows[0].situacao, "Guardada")
        self.assertEqual(rows[0].data_ultimo_despacho, "15/09/2026")
        self.assertEqual(novos, [])

    def test_processo_em_cache_nao_conta_como_novo_quando_numero_canonizado(self):
        """Cache antigo chaveado por nº de documento + linha com nº canônico
        canônico: processo conhecido não deve aparecer como "novo"."""
        target = "url/21260.002715/2026-53"
        prev_row = row("64534686", "Guardada", "h")
        prev_row.link_process = target
        previous = {"64534686": prev_row}
        found = [ProcessResult(number="64534686", url=target, title="t")]
        def analyze(p, prev, force, now):
            p.number = "21260.002715/2026-53"  # open_process canoniza via cabeçalho
            return row(p.number, "Cache", prev.hash_ultimo_despacho if prev else "h")
        rows, novos = build_rows(previous, found, analyze, False, now_str())
        self.assertEqual(rows[0].numero, "21260.002715/2026-53")
        self.assertEqual(rows[0].situacao, "Guardada")
        self.assertEqual(novos, [])

    def test_build_rows_loga_cada_processo_consultado(self):
        def analyze(p, prev, force, now):
            return row(p.number, "Nova análise", "h1")
        with self.assertLogs("sei-insights", level="INFO") as cm:
            build_rows({}, [pr("001"), pr("002")], analyze, False, "2026-09-22 10:00:00")
        joined = "\n".join(cm.output)
        self.assertIn("Consultando processo 001", joined)
        self.assertIn("Consultando processo 002", joined)


class LoggingTest(unittest.TestCase):
    def test_log_discovered_lista_periodo_e_processos(self):
        found = [pr("001"), pr("002")]
        with self.assertLogs("sei-insights", level="INFO") as cm:
            log_discovered(found, "18/09/2026", "25/09/2026", "MMulheres", "CTI")
        joined = "\n".join(cm.output)
        self.assertIn("Pesquisa de 18/09/2026 a 25/09/2026", joined)
        self.assertIn("órgão MMulheres | unidade CTI", joined)
        self.assertIn("2 processo(s) encontrado(s)", joined)
        self.assertIn("1) 001  (url/001)", joined)
        self.assertIn("2) 002  (url/002)", joined)

    def test_log_summary_lista_quantidades_e_processos(self):
        rows = [row("001", "Na CTI"), row("002", "Pendente de assinatura")]
        rows[1].status_coleta = "concluído (cache)"
        novos = [rows[0]]
        with self.assertLogs("sei-insights", level="INFO") as cm:
            log_summary(rows, novos, "18/09/2026", "25/09/2026")
        joined = "\n".join(cm.output)
        self.assertIn("Execução concluída (18/09/2026 a 25/09/2026)", joined)
        self.assertIn("2 processo(s), 1 novo(s)", joined)
        self.assertIn("1) 001 | Na CTI | concluído", joined)
        self.assertIn("2) 002 | Pendente de assinatura | concluído (cache)", joined)
        self.assertIn("status concluído: 1", joined)
        self.assertIn("status concluído (cache): 1", joined)
        self.assertIn("situação Na CTI: 1", joined)


class ArgParseTest(unittest.TestCase):
    def test_defaults(self):
        args = parse_arguments([])
        self.assertEqual(args.dias, 7)
        self.assertEqual(args.min_delay, 2.0)
        self.assertEqual(args.max_delay, 5.0)
        self.assertFalse(args.force)

    def test_dias_rejeita_invalido(self):
        with self.assertRaises(SystemExit):
            parse_arguments(["--dias", "-1"])

    def test_max_delay_menor_que_min(self):
        args = parse_arguments(["--min-delay", "5", "--max-delay", "2"])
        self.assertEqual(args.max_delay, 2.0)  # validação também é refletida em main()->2


class EmptyResultTest(unittest.TestCase):
    def test_calcula_resumo_vazio_sem_erro(self):
        from sei_insights.storage.report import build_resumo
        resumo = build_resumo([], [])
        self.assertEqual(resumo["total"], 0)
        self.assertEqual(resumo["novos"], 0)


class NowStrTest(unittest.TestCase):
    def test_formato_brasileiro(self):
        import re
        from datetime import datetime
        stamp = now_str()
        self.assertRegex(stamp, r"^\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}$")
        parsed = datetime.strptime(stamp, "%d/%m/%Y %H:%M:%S")
        self.assertTrue(parsed.year >= 2020)


# PDF mínimo de uma página contendo "Diante do exposto" com camada de texto.
PDF_WITH_TEXT_B64 = (
    "JVBERi0xLjMKJeLjz9MKMSAwIG9iago8PAovUHJvZHVjZXIgKHB5cGRmKQo+PgplbmRvYmoKMiAwIG9iago8PAovVHlwZSAvUGFnZXMKL0NvdW50IDEKL0tpZHMgWyA0IDAgUiBdCj4+CmVuZG9iagozIDAgb2JqCjw8Ci9UeXBlIC9DYXRhbG9nCi9QYWdlcyAyIDAgUgo+PgplbmRvYmoKNCAwIG9iago8PAovVHlwZSAvUGFnZQovUmVzb3VyY2VzIDw8Ci9Gb250IDw8Ci9GMSA8PAovVHlwZSAvRm9udAovU3VidHlwZSAvVHlwZTEKL0Jhc2VGb250IC9IZWx2ZXRpY2EKPj4KPj4KPj4KL01lZGlhQm94IFsgMC4wIDAuMCAyMDAgMjAwIF0KL1BhcmVudCAyIDAgUgovQ29udGVudHMgPDwKL0xlbmd0aCA0OAo+PgpzdHJlYW0KQlQgL0YxIDEyIFRmIDcyIDcyMCBUZCAoRGlhbnRlIGRvIGV4cG9zdG8pIFRqIEVUCmVuZHN0cmVhbQo+PgplbmRvYmoKeHJlZgowIDUKMDAwMDAwMDAwMCA2NTUzNSBmIAowMDAwMDAwMDE1IDAwMDAwIG4gCjAwMDAwMDAwNTQgMDAwMDAgbiAKMDAwMDAwMDExMyAwMDAwMCBuIAowMDAwMDAwMTYyIDAwMDAwIG4gCnRyYWlsZXIKPDwKL1NpemUgNQovUm9vdCAzIDAgUgovSW5mbyAxIDAgUgo+PgpzdGFydHhyZWYKNDIwCiUlRU9GCg=="
)

# PDF mínimo de uma página sem camada de texto extraível (digitalizado).
PDF_EMPTY_B64 = (
    "JVBERi0xLjMKJeLjz9MKMSAwIG9iago8PAovUHJvZHVjZXIgKHB5cGRmKQo+PgplbmRvYmoKMiAwIG9iago8PAovVHlwZSAvUGFnZXMKL0NvdW50IDEKL0tpZHMgWyA0IDAgUiBdCj4+CmVuZG9iagozIDAgb2JqCjw8Ci9UeXBlIC9DYXRhbG9nCi9QYWdlcyAyIDAgUgo+PgplbmRvYmoKNCAwIG9iago8PAovVHlwZSAvUGFnZQovUmVzb3VyY2VzIDw8Cj4+Ci9NZWRpYUJveCBbIDAuMCAwLjAgMjAwIDIwMCBdCi9QYXJlbnQgMiAwIFIKPj4KZW5kb2JqCnhyZWYKMCA1CjAwMDAwMDAwMDAgNjU1MzUgZiAKMDAwMDAwMDAxNSAwMDAwMCBuIAowMDAwMDAwMDU0IDAwMDAwIG4gCjAwMDAwMDAxMTMgMDAwMDAgbiAKMDAwMDAwMDE2MiAwMDAwMCBuIAp0cmFpbGVyCjw8Ci9TaXplIDUKL1Jvb3QgMyAwIFIKL0luZm8gMSAwIFIKPj4Kc3RhcnR4cmVmCjI1NgolJUVPRgo="
)


TREE_WITH_DESPACHO = """
<div class="infraArvore">
  <ul>
    <li>
      <input type="checkbox" value="100001">
      <span class="infraLabel">Processo Administrativo</span>
    </li>
    <li>
      <input type="checkbox" value="100002">
      <span class="infraLabel">Despacho 100002 - 10/09/2026</span>
    </li>
    <li>
      <input type="checkbox" value="100003">
      <span class="infraLabel">Despacho 100003 - 15/09/2026</span>
    </li>
    <li>
      <input type="checkbox" value="100004">
      <span class="infraLabel">Ofício 100004 - 16/09/2026</span>
    </li>
  </ul>
</div>
"""

TREE_SEM_DESPACHO = TREE_WITH_DESPACHO.replace(
    "Despacho 100002 - 10/09/2026", "Nota Técnica 100002 - 10/09/2026"
).replace(
    "Despacho 100003 - 15/09/2026", "Nota Técnica 100003 - 15/09/2026"
)

# Mesmo processo, mas o Despacho mais recente (100003) é restrito: a linha
# continua na árvore e tem data, só não tem checkbox para marcar. O SEI também
# pode renderizar o checkbox desabilitado em vez de omitir — as duas formas
# estão aqui porque dão resultado oposto antes da correção: a linha sem
# checkbox sumia da lista de candidatos e o processo era gravado com a data
# antiga, sem aviso nenhum.
TREE_DESPACHO_RESTRITO_SEM_CHECKBOX = TREE_WITH_DESPACHO.replace(
    '      <input type="checkbox" value="100003">\n'
    '      <span class="infraLabel">Despacho 100003 - 15/09/2026</span>',
    '      <span class="infraLabel">Despacho - 15/09/2026</span>',
)

TREE_DESPACHO_RESTRITO_CHECKBOX_DESABILITADO = TREE_WITH_DESPACHO.replace(
    '<input type="checkbox" value="100003">',
    '<input type="checkbox" value="100003" disabled>',
)


def docs_correlacionados():
    return [
        PublicDocument(number="100002", name="Despacho 100002 - 10/09/2026",
                       url="https://x/doc?d=100002"),
        PublicDocument(number="100003", name="Despacho 100003 - 15/09/2026",
                       url="https://x/doc?d=100003"),
        PublicDocument(number="100004", name="Ofício 100004 - 16/09/2026",
                       url="https://x/doc?d=100004"),
    ]


def rules_deterministicas():
    return RulesEngine({
        "fallback": {"situacao": "Em análise", "destino": "",
                     "acao_esperada": "", "pendencia_curta": ""},
        "regras": [
            {"pattern": "Diante do exposto", "situacao": "SCIENTIA CIENCIA",
             "destino": "", "acao_esperada": "", "pendencia_curta": ""}
        ],
    })


class FakeClient:
    def __init__(self, html="", docs=None, pdf_path=None, download_err=None,
                 despacho_link=True, publicos=None):
        self.html = html
        self.docs = docs or []
        self.pdf_path = pdf_path
        self.download_err = download_err
        self.despacho_link = despacho_link
        # Números com download público. None = `despacho_link` vale para todos.
        self.publicos = publicos
        self.open_process_calls = 0
        self.download_calls = 0
        self.tentados = []

    def open_process(self, p):
        self.open_process_calls += 1
        return self.html

    def extract_documents(self, html, url):
        return self.docs

    def _publico(self, numero):
        if self.publicos is not None:
            return numero in self.publicos
        return self.despacho_link

    def download_despacho(self, process_number, numero, serie):
        self.download_calls += 1
        self.tentados.append(numero)
        if self.download_err is not None:
            raise self.download_err
        if not self._publico(numero):
            return None
        return self.pdf_path, "sha256", "application/pdf"

    def download_document(self, process_number, document):
        self.download_calls += 1
        if self.download_err is not None:
            raise self.download_err
        return self.pdf_path, "sha256", "application/pdf"


def temp_pdf(tmp: str, name: str, b64: str) -> Path:
    path = Path(tmp) / name
    path.write_bytes(base64.b64decode(b64))
    return path


class FallbackDespachoRestritoTest(unittest.TestCase):
    """Despacho mais recente sem download público → tenta o anterior público.

    O SEI esconde documentos restritos: o Despacho existe na árvore, mas não
    oferece download público dele. Sem fallback, o processo era gravado como
    "Sem despacho público" e perdia o andamento mesmo tendo um Despacho
    público duas linhas abaixo — a planilha subestimava a situação do processo.

    A data gravada é a do Despacho REALMENTE LIDO, com aviso no log dizendo
    qual era o mais recente. Gravar a data do restrito sem tê-lo lido
    colocaria na planilha uma data que ninguém leu, e a classificação viria
    de outro documento sem nada na planilha indicating isso.
    """

    NOW = "2026-09-22 10:00:00"

    def setUp(self):
        self.rules = rules_deterministicas()
        self.p = pr("21260.003436/2026-15")

    def _client(self, tmp, publicos, b64=PDF_WITH_TEXT_B64):
        return FakeClient(
            html=TREE_WITH_DESPACHO,
            docs=docs_correlacionados(),
            pdf_path=temp_pdf(tmp, "d.pdf", b64) if b64 else None,
            publicos=publicos,
        )

    def test_usa_o_despacho_anterior_quando_o_mais_recente_e_restrito(self):
        """O mais recente (100003, 15/09) sem link → lê o 100002, de 10/09."""
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, publicos={"100002"})
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)

        self.assertEqual(r.data_ultimo_despacho, "10/09/2026")
        self.assertEqual(r.situacao, "SCIENTIA CIENCIA")
        self.assertEqual(r.status_coleta, "concluído")

    def test_hash_de_cache_identifica_o_mais_recente_nao_o_lido(self):
        """O hash é do mais recente, e é ele que faz o cache valer.

        Se o hash fosse do Despacho lido, a execução seguinte compararia o
        hash guardado (100002) com o do mais recente (100003), nunca
        bateria, e o processo seria baixado de novo toda vez — com o
        fallback ainda tentando o restrito antes de chegar no público.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, publicos={"100002"})
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(r.hash_ultimo_despacho,
                         despacho_hash("100003|15/09/2026|3:16/09/2026"))

    def test_processo_que_nao_andou_nao_baixa_de_novo_mesmo_com_fallback(self):
        """Segunda execução do mesmo processo: cache, sem tocar na rede."""
        with tempfile.TemporaryDirectory() as tmp:
            primeira = self._client(tmp, publicos={"100002"})
            r = analyze_process(primeira, self.p, None, False, self.NOW, self.rules)

            segunda = self._client(tmp, publicos={"100002"})
            r2 = analyze_process(segunda, self.p, r, False, self.NOW, self.rules)

        self.assertEqual(segunda.download_calls, 0)
        self.assertEqual(r2.status_coleta, "concluído (cache)")
        self.assertEqual(r2.data_ultimo_despacho, "10/09/2026")
        self.assertEqual(r2.situacao, r.situacao)

    def test_avisa_o_mais_recente_e_o_que_foi_lido(self):
        """O aviso tem que nomear os dois, senão o fallback é invisível.

        Sem o aviso, a planilha mostra 10/09 e não há como saber que existe
        um Despacho de 15/09 que não foi lido.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, publicos={"100002"})
            with self.assertLogs("sei-insights", level="WARNING") as cap:
                analyze_process(client, self.p, None, False, self.NOW, self.rules)

        aviso = "\n".join(cap.output)
        self.assertIn("100003", aviso)   # o restrito, que não foi lido
        self.assertIn("15/09/2026", aviso)
        self.assertIn("100002", aviso)   # o público, que foi lido
        self.assertIn("10/09/2026", aviso)

    def test_todos_restritos_continua_sem_despacho_publico(self):
        """Sem nenhum público, o resultado é o de antes: "Sem despacho público"."""
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, publicos=set())
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)

        self.assertEqual(r.situacao, "Sem despacho público")
        self.assertEqual(r.data_ultimo_despacho, "")
        self.assertEqual(r.hash_ultimo_despacho, "")

    def test_tentativas_param_no_primeiro_que_funciona(self):
        """Com dois públicos, não sai caçando o terceiro depois do segundo.

        Gasta CAPTCHA e rede à toa, e o resultado seria o mesmo.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, publicos={"100002", "100003"})
            analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 1)

    def test_fallback_nao_tenta_mais_que_os_despachos_da_arvore(self):
        """Tenta uma vez por Despacho e desiste: a lista é finita."""
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, publicos=set())
            analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 2)  # 100003 e 100002

    def test_mais_recente_publico_nao_toca_no_anterior(self):
        """O caminho comum não muda: uma tentativa só, a do mais recente."""
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, publicos={"100002", "100003"})
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(r.data_ultimo_despacho, "15/09/2026")
        self.assertEqual(client.download_calls, 1)


class DespachoRestritoSemCheckboxTest(unittest.TestCase):
    """Restrito aparece na árvore, mas sem checkbox para marcar.

    Aqui o problema não é o fallback cair no documento errado: é o documento
    mais recente SUMIR. A linha sem checkbox não tinha número, e o parser
    descartava qualquer linha sem número — então o processo era gravado com a
    data do Despacho anterior e sem aviso, como se não tivesse se movido.
    """

    NOW = "2026-09-22 10:00:00"

    def setUp(self):
        self.rules = rules_deterministicas()
        self.p = pr("21260.003436/2026-15")

    def _client(self, tmp, html, b64=PDF_WITH_TEXT_B64):
        return FakeClient(
            html=html,
            docs=docs_correlacionados(),
            pdf_path=temp_pdf(tmp, "d.pdf", b64) if b64 else None,
            publicos={"100002"},
        )

    def test_restrito_sem_checkbox_cai_no_anterior_como_o_restrito_desabilitado(self):
        """As duas formas de renderizar o restrito dão o mesmo resultado."""
        for nome, html in (
            ("sem checkbox", TREE_DESPACHO_RESTRITO_SEM_CHECKBOX),
            ("checkbox desabilitado", TREE_DESPACHO_RESTRITO_CHECKBOX_DESABILITADO),
        ):
            with self.subTest(nome=nome), tempfile.TemporaryDirectory() as tmp:
                client = self._client(tmp, html)
                r = analyze_process(client, self.p, None, False, self.NOW, self.rules)
                self.assertEqual(r.data_ultimo_despacho, "10/09/2026")
                self.assertEqual(r.situacao, "SCIENTIA CIENCIA")

    def test_restrito_sem_checkbox_avisa_que_existe_mais_recente(self):
        """O aviso tem que apontar a data do restrito, mesmo sem número.

        É a única forma de o log dizer que o processo andou depois da data
        gravada: o restrito não tem número para citar, mas tem data.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_DESPACHO_RESTRITO_SEM_CHECKBOX)
            with self.assertLogs("sei-insights", level="WARNING") as cap:
                analyze_process(client, self.p, None, False, self.NOW, self.rules)

        aviso = "\n".join(cap.output)
        self.assertIn("15/09/2026", aviso)   # o restrito, que não foi lido
        self.assertIn("100002", aviso)       # o público, que foi lido
        self.assertIn("10/09/2026", aviso)

    def test_restrito_sem_checkbox_avisa_o_motivo(self):
        """"Sem download público" é vago; o motivo é não ter checkbox.

        O usuário precisa distinguir "não há PDF porque é restrito" de
        "falhou a geração" — as duas coisas tomam caminhos de código diferentes.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_DESPACHO_RESTRITO_SEM_CHECKBOX)
            with self.assertLogs("sei-insights", level="WARNING") as cap:
                analyze_process(client, self.p, None, False, self.NOW, self.rules)

        self.assertIn("restrito", "\n".join(cap.output).lower())

    def test_nao_gasta_tentativa_de_download_com_o_restrito(self):
        """Restrito sem checkbox não tem chave para marcar: não há o que tentar.

        Sem o `numero`, a tentativa seria marcar um checkbox de valor vazio —
        uma ida à rede e ao CAPTCHA garantidamente inútil.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_DESPACHO_RESTRITO_SEM_CHECKBOX)
            analyze_process(client, self.p, None, False, self.NOW, self.rules)

        self.assertEqual(client.tentados, ["100002"])

    def test_hash_de_cache_muda_quando_o_restrito_e_o_mesmo(self):
        """A identidade do restrito tem de ser estável e distinta da do público.

        Estável, para o cache não reprocessar o processo todo dia; distinta da
        do público, para que o cache do processo não "bata" por acidente. Como
        o restrito não tem número, o número é substituído pelo rótulo
        `restrito` — e é esse rótulo que entra no hash.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_DESPACHO_RESTRITO_SEM_CHECKBOX)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)

        # assinatura_janela da árvore restrita => "3:16/09/2026" (último nó: Ofício 100004)
        self.assertEqual(r.hash_ultimo_despacho,
                         despacho_hash("restrito|15/09/2026|3:16/09/2026"))
        self.assertNotEqual(r.hash_ultimo_despacho,
                            despacho_hash("100002|10/09/2026|3:16/09/2026"))

    def test_hash_identico_na_segunda_execucao_da_no_cache(self):
        """A correção não pode ter quebrado o cache."""
        with tempfile.TemporaryDirectory() as tmp:
            primeira = self._client(tmp, TREE_DESPACHO_RESTRITO_SEM_CHECKBOX)
            r = analyze_process(primeira, self.p, None, False, self.NOW, self.rules)

            segunda = self._client(tmp, TREE_DESPACHO_RESTRITO_SEM_CHECKBOX)
            r2 = analyze_process(segunda, self.p, r, False, self.NOW, self.rules)

        self.assertEqual(segunda.download_calls, 0)
        self.assertEqual(r2.status_coleta, "concluído (cache)")
        self.assertEqual(r2.hash_ultimo_despacho, r.hash_ultimo_despacho)

    def test_todos_restritos_sem_checkbox_continua_sem_despacho_publico(self):
        """Nenhum selecionável: mesmo resultado de antes, sem PDF e sem data.

        Os dois restritos aparecem de formas diferentes de propósito — um sem
        checkbox, outro com checkbox desabilitado. Nenhum dos dois é
        selecionável, então nenhum vira tentativa.
        """
        html = TREE_WITH_DESPACHO.replace(
            '      <input type="checkbox" value="100003">',
            '      <input type="checkbox" value="100003" disabled>',
        ).replace(
            '      <input type="checkbox" value="100002">\n'
            '      <span class="infraLabel">Despacho 100002 - 10/09/2026</span>',
            '      <span class="infraLabel">Despacho - 10/09/2026</span>',
        )
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient(
                html=html,
                docs=docs_correlacionados(),
                pdf_path=temp_pdf(tmp, "d.pdf", PDF_WITH_TEXT_B64),
                publicos=set(),
            )
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)

        self.assertEqual(r.situacao, "Sem despacho público")
        self.assertEqual(r.data_ultimo_despacho, "")
        self.assertEqual(client.tentados, [])


class AnalyzePipelineTest(unittest.TestCase):
    NOW = "2026-09-22 10:00:00"

    def setUp(self):
        self.rules = rules_deterministicas()
        self.p = pr("21260.003436/2026-15")
        # assinatura_janela(TREE_WITH_DESPACHO) => "3:16/09/2026" (último nó: Ofício 100004)
        self.h100003 = despacho_hash("100003|15/09/2026|3:16/09/2026")

    def _client(self, tmp, html, b64, download_err=None, despacho_link=True):
        return FakeClient(
            html=html,
            docs=docs_correlacionados(),
            pdf_path=temp_pdf(tmp, "d.pdf", b64) if b64 else None,
            download_err=download_err,
            despacho_link=despacho_link,
        )

    def test_despacho_encontrado_aplica_regra(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_WITH_DESPACHO, PDF_WITH_TEXT_B64)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 1)
        self.assertEqual(r.situacao, "SCIENTIA CIENCIA")
        self.assertEqual(r.data_ultimo_despacho, "15/09/2026")
        self.assertEqual(r.hash_ultimo_despacho, self.h100003)
        self.assertEqual(r.status_coleta, "concluído")
        self.assertEqual(r.numero, self.p.number)
        self.assertEqual(r.link_process, self.p.url)

    def test_despacho_sem_link_publico_nao_baixa(self):
        """Despacho na árvore sem link público não é baixado.

        O download é por CLIQUE no link da árvore; sem link público
        (restrito), download_despacho devolve None e a linha vira
        "Sem despacho público" sem tentar baixar.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient(html=TREE_WITH_DESPACHO,
                                docs=docs_correlacionados(),
                                pdf_path=None, despacho_link=False)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(r.situacao, "Sem despacho público")
        self.assertEqual(r.data_ultimo_despacho, "")
        self.assertEqual(r.hash_ultimo_despacho, "")
        self.assertEqual(r.status_coleta, "concluído")

    def test_sem_despacho_publico_nao_baixa(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_SEM_DESPACHO, PDF_WITH_TEXT_B64)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 0)
        self.assertEqual(r.situacao, "Sem despacho público")
        self.assertEqual(r.data_ultimo_despacho, "")
        self.assertEqual(r.hash_ultimo_despacho, "")
        self.assertEqual(r.status_coleta, "concluído")

    def test_texto_vazio_digitalizado_mantem_hash_do_identificador(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_WITH_DESPACHO, PDF_EMPTY_B64)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 1)
        self.assertEqual(r.situacao, "Texto não extraível (digitalizado?)")
        self.assertEqual(r.data_ultimo_despacho, "15/09/2026")
        self.assertEqual(r.hash_ultimo_despacho, self.h100003)
        self.assertEqual(r.status_coleta, "concluído")

    def test_cache_reutilizavel_nao_baixa_e_preserva_dados(self):
        prev = row(self.p.number, "Aguardando retorno", hash_=self.h100003)
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_WITH_DESPACHO, PDF_WITH_TEXT_B64)
            r = analyze_process(client, self.p, prev, False, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 0)
        self.assertEqual(r.data_ultimo_despacho, prev.data_ultimo_despacho)
        self.assertEqual(r.hash_ultimo_despacho, self.h100003)
        self.assertEqual(r.status_coleta, "concluído (cache)")
        self.assertEqual(r.situacao, prev.situacao)

    def test_force_reanalisa_mesmo_com_cache(self):
        prev = row(self.p.number, "Aguardando retorno", hash_=self.h100003)
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_WITH_DESPACHO, PDF_WITH_TEXT_B64)
            r = analyze_process(client, self.p, prev, True, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 1)
        self.assertEqual(r.data_ultimo_despacho, "15/09/2026")
        self.assertEqual(r.situacao, "SCIENTIA CIENCIA")

    def test_erro_no_download_vira_linha_de_erro_em_build_rows(self):
        client = FakeClient(html=TREE_WITH_DESPACHO, docs=docs_correlacionados(),
                            download_err=RuntimeError("boom download"),
                            despacho_link=True)

        def analyze(p, prev, force, now):
            return analyze_process(client, p, prev, force, now, self.rules)

        rows, novos = build_rows({}, [self.p], analyze, False, self.NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status_coleta, "erro: boom download")
        self.assertEqual(rows[0].situacao, "Erro / retry")
        self.assertEqual(novos, rows)


TREE_ENCERRADA = """
<div class="infraArvore">
  <ul>
    <li>
      <input type="checkbox" value="100002">
      <span class="infraLabel">Despacho 100002 - 10/09/2026</span>
    </li>
    <li>
      <input type="checkbox" value="100005">
      <span class="infraLabel">Termo de Encerramento de Processo Eletrônico 100005 - 01/10/2026</span>
    </li>
  </ul>
</div>
"""

TREE_ENCERRADA_COM_OFICIO_DEPOIS = """
<div class="infraArvore">
  <ul>
    <li>
      <input type="checkbox" value="100002">
      <span class="infraLabel">Despacho 100002 - 10/09/2026</span>
    </li>
    <li>
      <input type="checkbox" value="100005">
      <span class="infraLabel">Termo de Encerramento de Processo Eletrônico 100005 - 30/09/2026</span>
    </li>
    <li>
      <input type="checkbox" value="100006">
      <span class="infraLabel">Ofício 100006 - 02/10/2026</span>
    </li>
  </ul>
</div>
"""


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
        html = """
        <div class="infraArvore"><ul>
          <li><input type="checkbox" value="100001"><span class="infraLabel">Processo Administrativo</span></li>
          <li><input type="checkbox" value="100002"><span class="infraLabel">Despacho 100002 - 10/09/2026</span></li>
          <li><input type="checkbox" value="100003"><span class="infraLabel">Despacho 100003 - 15/09/2026</span></li>
        </ul></div>
        """
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient(html=html, docs=docs_correlacionados(),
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


class ProcessoEncerradoTest(unittest.TestCase):
    """Termo de Encerramento como último documento fecha o processo.

    Nesse caso não há andamento a classificar: o script não deve gastar
    download/CAPTCHA nem reportar a situação do despacho antigo como se
    fosse a atual. A situação avisa o usuário para confirmar no SEI.
    """

    NOW = "2026-10-02 10:00:00"

    def setUp(self):
        self.rules = rules_deterministicas()
        self.p = pr("21260.003436/2026-15")

    def _client(self, tmp, html):
        return FakeClient(
            html=html,
            docs=docs_correlacionados(),
            pdf_path=temp_pdf(tmp, "d.pdf", PDF_WITH_TEXT_B64),
            despacho_link=True,
        )

    def test_termo_no_fim_nao_baixa_e_marca_encerrado(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_ENCERRADA)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 0)
        self.assertEqual(r.situacao, "Encerrado (verificar manualmente)")
        self.assertEqual(r.data_ultimo_despacho, "01/10/2026")
        self.assertEqual(r.destino, "")
        self.assertEqual(r.status_coleta, "concluído")
        self.assertEqual(r.hash_ultimo_despacho,
                         despacho_hash("encerrado|100005|01/10/2026"))

    def test_termo_encerrado_reaproveita_cache(self):
        prev = row(self.p.number, "Encerrado (verificar manualmente)",
                   despacho_hash("encerrado|100005|01/10/2026"))
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_ENCERRADA)
            r = analyze_process(client, self.p, prev, False, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 0)
        self.assertEqual(r.status_coleta, "concluído (cache)")
        self.assertEqual(r.situacao, prev.situacao)

    def test_termo_no_meio_do_processo_analisa_normalmente(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, TREE_ENCERRADA_COM_OFICIO_DEPOIS)
            r = analyze_process(client, self.p, None, False, self.NOW, self.rules)
        self.assertEqual(client.download_calls, 1)
        self.assertEqual(r.situacao, "SCIENTIA CIENCIA")


class DateWindowTest(unittest.TestCase):
    def test_deriva_inicio_de_hoje_menos_dias(self):
        args = parse_arguments(["--dias", "7"])
        inicio, fim = _date_window(args, datetime(2026, 9, 25))
        self.assertEqual(inicio, "18/09/2026")
        self.assertEqual(fim, "25/09/2026")

    def test_inicio_fim_explicitos_substituem_dias(self):
        args = parse_arguments(["--inicio", "01/09/2026", "--fim", "22/09/2026"])
        inicio, fim = _date_window(args, datetime(2026, 9, 25))
        self.assertEqual((inicio, fim), ("01/09/2026", "22/09/2026"))

    def test_inicio_vazio_deriva_quando_fim_explicito(self):
        args = parse_arguments(["--inicio", "", "--fim", "22/09/2026"])
        inicio, fim = _date_window(args, datetime(2026, 9, 25))
        self.assertEqual(inicio, "18/09/2026")
        self.assertEqual(fim, "22/09/2026")