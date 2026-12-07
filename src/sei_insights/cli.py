from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

from sei_insights.config import (
    STATE_DIR, DATABASE_PATH, REGRAS_JSON, EVENTOS_JSON, REGRAS_ANDAMENTO_JSON,
    DEFAULT_ORGAO, DEFAULT_UNIDADE,
    DEFAULT_DIAS, DEFAULT_MIN_DELAY, DEFAULT_MAX_DELAY, DEFAULT_SAIDA,
    DEFAULT_TIMEOUT_MS,
)
from sei_insights.storage.report import build_resumo, write_spreadsheet
from sei_insights.clients.sei_client import ProcessResult, SeiClient
from sei_insights.storage.mirror import MirrorStore, ProcessRow, despacho_hash
from sei_insights.clients.rate_limit import RateLimiter
from sei_insights.config.rules import AndamentoEngine, RulesEngine
from sei_insights.documents.janela import assinatura_janela, detectar_andamento_apos_despacho
from sei_insights.documents.text_ing import extract_text_from_pdf
from sei_insights.documents.tree import (
    despachos_ordenados, parse_tree, processo_encerrado,
)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)-8s | %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("sei-insights")

BROWSER_STATE_PATH = STATE_DIR / "browser_state.json"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)


def now_str() -> str:
    return datetime.now().strftime("%d/%m/%Y %H:%M:%S")


def parse_arguments(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SEI Insights")
    parser.add_argument("--orgao", default=DEFAULT_ORGAO)
    parser.add_argument("--unidade", default=DEFAULT_UNIDADE)
    parser.add_argument("--dias", type=int, default=DEFAULT_DIAS)
    parser.add_argument("--inicio", default=None)
    parser.add_argument("--fim", default=None)
    parser.add_argument("--manual-captcha", action="store_true")
    parser.add_argument("--min-delay", type=float, default=DEFAULT_MIN_DELAY)
    parser.add_argument("--max-delay", type=float, default=DEFAULT_MAX_DELAY)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--saida", default=DEFAULT_SAIDA)
    args = parser.parse_args(argv)
    if args.dias <= 0:
        parser.error("--dias deve ser > 0")
    if args.min_delay < 0:
        parser.error("--min-delay não pode ser negativo")
    return args


AnalyzeCallable = Callable[[ProcessResult, Optional[ProcessRow], bool, str], ProcessRow]


def log_discovered(
    found: list[ProcessResult],
    inicio: str,
    fim: str,
    orgao: str,
    unidade: str,
) -> None:
    """Loga o período pesquisado e a listagem dos processos encontrados."""
    logger.info(
        "Pesquisa de %s a %s | órgão %s | unidade %s: %d processo(s) encontrado(s)",
        inicio, fim, orgao, unidade, len(found),
    )
    for i, p in enumerate(found, start=1):
        logger.info("  %d) %s  (%s)", i, p.number, p.url)


def log_summary(
    rows: list[ProcessRow],
    novos: list[ProcessRow],
    inicio: str,
    fim: str,
) -> None:
    """Loga o resumo final: listagem dos processos consultados e quantidades."""
    resumo = build_resumo(rows, novos)
    logger.info(
        "Execução concluída (%s a %s): %d processo(s), %d novo(s).",
        inicio, fim, resumo["total"], resumo["novos"],
    )
    logger.info("Processos consultados:")
    for i, r in enumerate(rows, start=1):
        logger.info("  %d) %s | %s | %s", i, r.numero, r.situacao, r.status_coleta)
    for status, n in sorted(resumo["por_status"].items()):
        logger.info("  status %s: %d", status, n)
    for situacao, n in sorted(resumo["por_situacao"].items()):
        logger.info("  situação %s: %d", situacao, n)


def build_rows(
    previous: dict[str, ProcessRow],
    found: list[ProcessResult],
    analyze: AnalyzeCallable,
    force: bool,
    now: str,
) -> tuple[list[ProcessRow], list[ProcessRow]]:
    rows: list[ProcessRow] = []
    novos: list[ProcessRow] = []
    # Cache também casa pela URL do processo: a descoberta pode vir por nº de
    # documento (data-prot) numa execução e por nº canônico noutra; a URL da
    # página do processo é a identidade estável entre execuções.
    previous_by_link: dict[str, ProcessRow] = {
        prev_row.link_process: prev_row
        for prev_row in previous.values()
        if prev_row.link_process
    }
    for p in found:
        logger.info("Consultando processo %s", p.number)
        prev = previous.get(p.number) or previous_by_link.get(p.url)
        row = None
        # Pula analyze se houver cache, não forçado, E hash bate (mesmo último despacho)
        if prev is not None and not force:
            # analyze() deve retornar linha com hash_ultimo_despacho atualizado
            # Chamamos analyze para obter hash atual, mas se bate com prev, mantemos cache
            try:
                current_row = analyze(p, prev, force, now)
                if current_row.hash_ultimo_despacho == prev.hash_ultimo_despacho:
                    # Hash inalterado: usa dados do cache
                    row = ProcessRow(
                        numero=p.number, data_execucao=now,
                        data_ultimo_despacho=prev.data_ultimo_despacho,
                        situacao=prev.situacao, destino=prev.destino, acao_esperada=prev.acao_esperada,
                        pendencia_curta=prev.pendencia_curta, link_process=p.url,
                        status_coleta="concluído (cache)", hash_ultimo_despacho=prev.hash_ultimo_despacho,
                        andamento_apos_despacho=prev.andamento_apos_despacho,
                    )
                else:
                    # Hash mudou (novo despacho): usa análise fresca
                    row = current_row
            except Exception as exc:
                logger.warning("Erro ao analisar %s: %s", p.number, exc)
                row = ProcessRow(
                    numero=p.number, data_execucao=now, data_ultimo_despacho="",
                    situacao="Erro / retry", destino="", acao_esperada="",
                    pendencia_curta="", link_process=p.url,
                    status_coleta=f"erro: {exc}", hash_ultimo_despacho="",
                    andamento_apos_despacho="",
                )
        else:
            try:
                row = analyze(p, prev, force, now)
            except Exception as exc:
                logger.warning("Erro ao analisar %s: %s", p.number, exc)
                row = ProcessRow(
                    numero=p.number, data_execucao=now, data_ultimo_despacho="",
                    situacao="Erro / retry", destino="", acao_esperada="",
                    pendencia_curta="", link_process=p.url,
                    status_coleta=f"erro: {exc}", hash_ultimo_despacho="",
                    andamento_apos_despacho="",
                )
        rows.append(row)
        if prev is None:
            novos.append(row)
    return rows, novos


def _date_window(args: argparse.Namespace, today: datetime) -> tuple[str, str]:
    """Deriva a janela de datas DD/MM/YYYY para a pesquisa.

    Opera com qualquer objeto com atributos `inicio`, `fim` e `dias`
    (testável sem argparse). `today` é injetado para determinismo.
    """
    if args.inicio in (None, ""):
        inicio = (today - timedelta(days=args.dias)).strftime("%d/%m/%Y")
    else:
        inicio = args.inicio
    if args.fim in (None, ""):
        fim = today.strftime("%d/%m/%Y")
    else:
        fim = args.fim
    return inicio, fim


def create_browser(playwright: Playwright, *, headless: bool) -> tuple[Browser, BrowserContext, Page]:
    """Cria Browser/Context/Page reaproveitando o estado anterior (cookies)."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    browser = playwright.chromium.launch(headless=headless)
    context_kwargs = {
        "user_agent": USER_AGENT,
        "locale": "pt-BR",
        "timezone_id": "America/Sao_Paulo",
        "accept_downloads": True,
    }
    if BROWSER_STATE_PATH.exists():
        context_kwargs["storage_state"] = str(BROWSER_STATE_PATH)
    context = browser.new_context(**context_kwargs)
    context.set_default_timeout(DEFAULT_TIMEOUT_MS)
    page = context.new_page()
    page.on("dialog", lambda dialog: dialog.dismiss())
    return browser, context, page


def save_browser_state(context: BrowserContext) -> None:
    """Salva cookies/local storage do contexto para a próxima execução."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        context.storage_state(path=str(BROWSER_STATE_PATH))
    except Exception as exc:
        logger.warning("Não foi possível salvar estado do navegador: %s", exc)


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
    """Pipeline completo de análise de um processo público.

    Abre a página, correlaciona a árvore documental, escolhe o último
    despacho e, só quando necessário, baixa o PDF e classifica o texto.
    O hash identifica o despacho (número|data), nunca o texto: assim um
    PDF digitalizado não congela o cache.

    FALLBACK: o Despacho mais recente pode existir na árvore e mesmo assim não
    ter download público (documento restrito — o SEI esconde o link). Nesses
    casos tentamos os Despachos anteriores, em ordem decrescente de data, até
    um que o SEI ofereça. Gravar "Sem despacho público" logo ali perderia o
    andamento de um processo que tem despacho público duas linhas abaixo.

    A data gravada é a do Despacho REALMENTE lido, não a do restrito: a
    classificação vem do documento que foi lido, e atribuir a data de outro
    colocaria na planilha um marco temporal que ninguém leu. O aviso no log
    nomeia os dois, então a diferença fica registrada.

    Limitação conhecida: o cache é pela identidade do Despacho mais recente, e
    ele é conferido ANTES de qualquer download. Se o Despacho mais recente for
    restrito hoje e virar público amanhã, a execução seguinte reaproveita o
    cache e continua lendo o anterior, sem tentar o novo — só um movimento do
    processo faz o fallback ser reavaliado.
    """
    html = client.open_process(p)
    nodes = parse_tree(html)

    # Um "Termo de Encerramento de Processo Eletrônico" como ÚLTIMO documento
    # fecha o processo. Não há andamento posterior a classificar, então baixar
    # despacho gastaria CAPTCHA para reportar a situação de um processo que já
    # acabou. A situação avisa o usuário para confirmar no SEI — o script não
    # pode afirmar sozinho que o processo não andou mais.
    encerrado = processo_encerrado(nodes)
    if encerrado is not None:
        novo_hash = despacho_hash(
            f"encerrado|{encerrado.numero or 'restrito'}|{encerrado.data}"
        )
        if prev is not None and not force and prev.hash_ultimo_despacho == novo_hash:
            # Mesmo encerramento já registrado: reaproveita a linha inteira.
            return ProcessRow(
                numero=p.number, data_execucao=now,
                data_ultimo_despacho=prev.data_ultimo_despacho,
                situacao=prev.situacao, destino=prev.destino,
                acao_esperada=prev.acao_esperada,
                pendencia_curta=prev.pendencia_curta,
                link_process=p.url, status_coleta="concluído (cache)",
                hash_ultimo_despacho=novo_hash,
                andamento_apos_despacho="",
            )
        logger.info(
            "Processo %s: último documento é o Termo de Encerramento de "
            "Processo Eletrônico (%s, %s). Processo encerrado; não baixei "
            "despacho.",
            p.number, encerrado.numero or "(sem número)",
            encerrado.data or "(sem data)",
        )
        return ProcessRow(
            numero=p.number, data_execucao=now,
            data_ultimo_despacho=encerrado.data,
            situacao="Encerrado (verificar manualmente)", destino="",
            acao_esperada="",
            pendencia_curta="Confirmar o encerramento do processo no SEI",
            link_process=p.url, status_coleta="concluído",
            hash_ultimo_despacho=novo_hash,
            andamento_apos_despacho="",
        )

    candidatos = despachos_ordenados(nodes)

    if not candidatos:
        # Sem despacho na árvore: não há o que baixar.
        #
        # O processo continua sendo gravado na planilha, com a situação
        # "Sem despacho público" preenchida. A contagem de PDFs em downloads/
        # é MENOR que a de registros por exatamente estes processos — e isso
        # é o comportamento correto, não perda de coleta.
        #
        # Exemplo medido (01/01/2026 a 31/03/2026, CGATI/MMULheres):
        # 67 processos gravados, 16 sem despacho público, 51 PDFs em
        # downloads/ — 67 - 16 = 51, fecha dos dois lados.
        #
        # Os dois motivos possíveis de cair aqui ainda não são distinguíveis
        # pelo log: o processo realmente não tem despacho público, ou tem e
        # não está em #tblDocumentos (nomenclatura diferente, outra seção da
        # árvore, ou documento restrito que o SEI oculta). Diagnóstico
        # futuro: registrar o que a página do processo tem (tipo e quantidade
        # de documentos na árvore) para separar os dois casos.
        return ProcessRow(
            numero=p.number, data_execucao=now, data_ultimo_despacho="",
            situacao="Sem despacho público", destino="", acao_esperada="",
            pendencia_curta="", link_process=p.url,
            status_coleta="concluído", hash_ultimo_despacho="",
            andamento_apos_despacho="",
        )

    # A identidade do cache é a do Despacho MAIS RECENTE, não a do que acabar
    # sendo lido: assim "o processo não se moveu" dispensa download mesmo
    # quando o mais recente é restrito e a leitura sempre cai no anterior.
    # `numero` vazio = restrito sem checkbox: a data continua sendo a
    # identidade, com um rótulo no lugar do número que não existe. Para os
    # Despachos com checkbox o formato fica idêntico ao de sempre, então o
    # cache dos processos já coletados não é invalidado por esta mudança.
    mais_recente = candidatos[0]
    sig = assinatura_janela(nodes)
    identificador = f"{mais_recente.numero or 'restrito'}|{mais_recente.data}|{sig}"
    novo_hash = despacho_hash(identificador)

    if prev is not None and not force and prev.hash_ultimo_despacho == novo_hash:
        # Mesmo último despacho já analisado: reaproveita o cache completo.
        return ProcessRow(
            numero=p.number, data_execucao=now,
            data_ultimo_despacho=prev.data_ultimo_despacho,
            situacao=prev.situacao, destino=prev.destino,
            acao_esperada=prev.acao_esperada, pendencia_curta=prev.pendencia_curta,
            link_process=p.url, status_coleta="concluído (cache)",
            hash_ultimo_despacho=novo_hash,
            andamento_apos_despacho=prev.andamento_apos_despacho,
        )

    # O download é por CLIQUE no link da árvore do SEI (download_despacho).
    # Sem link público, aquele despacho é pulado e o próximo da lista é
    # tentado; se nenhum servir, o processo vira "Sem despacho público".
    lido = None
    result = None
    for despacho in candidatos:
        # Um Despacho restrito aparece na árvore sem checkbox selecionável, e
        # `numero` é justamente a chave que marca esse checkbox. Sem chave não
        # há o que pedir ao SEI: a tentativa seria marcar um checkbox de valor
        # vazio, gastando rede e CAPTCHA para não dar em nada.
        if not despacho.selecionavel:
            continue
        result = client.download_despacho(
            p.number, despacho.numero, despacho.serie,
        )
        if result is not None:
            lido = despacho
            break

    if lido is None:
        # Mesmo tratamento do caso acima: o despacho existe na árvore, mas o
        # SEI não oferece download público dele. Também gera registro sem PDF.
        return ProcessRow(
            numero=p.number, data_execucao=now, data_ultimo_despacho="",
            situacao="Sem despacho público", destino="", acao_esperada="",
            pendencia_curta="", link_process=p.url,
            status_coleta="concluído", hash_ultimo_despacho="",
            andamento_apos_despacho="",
        )

    if lido is not mais_recente:
        # O restrito sem checkbox não tem número para citar — o número é a
        # chave do checkbox, e checkbox não há. Dizer apenas "não tem download
        # público" esconderia a diferença entre "o SEI não oferece o PDF" e
        # "o SEI nem chegou a oferecer a opção", que é justamente o que o
        # usuário precisa saber para entender a data da planilha.
        quem = (
            f"{mais_recente.numero}, {mais_recente.data or '(sem data)'}"
            if mais_recente.numero
            else "restrito, sem checkbox para marcar, "
                 f"{mais_recente.data or '(sem data)'}"
        )
        logger.warning(
            "Despacho mais recente (%s) não tem download público. "
            "Classifiquei o Despacho anterior (%s, %s), que é público — a "
            "data gravada é a do documento lido. Se este processo andou "
            "depois de %s, o andamento real está mais adiantado do que a "
            "planilha mostra.",
            quem,
            lido.numero, lido.data or "(sem data)",
            lido.data or "(sem data)",
        )

    andamento_apos_despacho = ""
    if eventos is not None and andamento_engine is not None:
        andamento_apos_despacho = detectar_andamento_apos_despacho(
            nodes, lido, prev=prev, eventos=eventos,
            andamento_engine=andamento_engine, client=client, process_number=p.number,
        )

    path, _, _ = result
    text = extract_text_from_pdf(path)

    if text == "":
        situacao = "Texto não extraível (digitalizado?)"
        destino = acao_esperada = pendencia_curta = ""
    else:
        r = rules.classify(text)
        situacao = r.situacao
        destino = r.destino
        acao_esperada = r.acao_esperada
        pendencia_curta = r.pendencia_curta

    return ProcessRow(
        numero=p.number, data_execucao=now,
        data_ultimo_despacho=lido.data,
        situacao=situacao, destino=destino, acao_esperada=acao_esperada,
        pendencia_curta=pendencia_curta, link_process=p.url,
        status_coleta="concluído", hash_ultimo_despacho=novo_hash,
        andamento_apos_despacho=andamento_apos_despacho,
    )


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_arguments(argv)
    if args.max_delay < args.min_delay:
        logger.error("--max-delay deve ser >= --min-delay.")
        return 2
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    store = MirrorStore(DATABASE_PATH)
    store.open()
    try:
        previous = store.load_snapshot()
        now = now_str()
        rules = RulesEngine.from_file(REGRAS_JSON)
        eventos = json.loads(Path(EVENTOS_JSON).read_text(encoding="utf-8")) if Path(EVENTOS_JSON).exists() else {"regras_arvore": [], "cumprimentos": [], "series_ignoradas": [], "limite_downloads": 2}
        andamento_engine = AndamentoEngine.from_file(REGRAS_ANDAMENTO_JSON) if Path(REGRAS_ANDAMENTO_JSON).exists() else AndamentoEngine({})
        rate_limiter = RateLimiter(args.min_delay, args.max_delay)
        inicio, fim = _date_window(args, datetime.now())

        browser: Optional[Browser] = None
        context: Optional[BrowserContext] = None
        rows: list[ProcessRow] = []
        novos: list[ProcessRow] = []
        with sync_playwright() as playwright:
            try:
                browser, context, page = create_browser(playwright, headless=False)
                client = SeiClient(context=context, page=page, rate_limiter=rate_limiter)
                client.use_manual_captcha = args.manual_captcha

                found = client.search_processes(args.orgao, args.unidade, inicio, fim)
                log_discovered(found, inicio, fim, args.orgao, args.unidade)

                def analyze(p: ProcessResult, prev: Optional[ProcessRow],
                            force: bool, now: str) -> ProcessRow:
                    return analyze_process(client, p, prev, force, now, rules, eventos, andamento_engine)

                rows, novos = build_rows(previous, found, analyze, args.force, now)
            finally:
                # Fechamos o context/browser AINDA DENTRO do bloco
                # `with sync_playwright()`: depois disso o event loop já
                # está parado e o close() falha com "Event loop is closed!".
                if context is not None:
                    save_browser_state(context)
                    try:
                        context.close()
                    except Exception as exc:
                        logger.warning(
                            "Não foi possível fechar o contexto: %s", exc,
                        )
                if browser is not None:
                    try:
                        browser.close()
                    except Exception as exc:
                        logger.warning(
                            "Não foi possível fechar o navegador: %s", exc,
                        )

        write_spreadsheet(
            Path(args.saida), rows,
            build_resumo(rows, novos, now, f"{inicio} a {fim}"),
        )
        store.replace_snapshot(rows)
        log_summary(rows, novos, inicio, fim)
        return 0
    finally:
        store.close()