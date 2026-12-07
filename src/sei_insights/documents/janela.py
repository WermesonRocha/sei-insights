from __future__ import annotations

import logging
import re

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
        # Sem posição maior fica fora; nó sem data legível entra só por posição.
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
    texto_mais_recente_nao_extraivel = False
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
                texto_mais_recente_nao_extraivel = True
            continue
        achado = andamento_engine.classify(text, data=node.data, serie=node.serie, titulo=node.titulo)
        if achado:
            return achado

    # nada decidiu no Nível 2: fallback descreve o nó mais recente
    return _fallback(
        janela,
        leitura_falhou=falha_no_mais_recente and not texto_mais_recente_nao_extraivel,
        texto_nao_lido=texto_mais_recente_nao_extraivel,
    )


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
