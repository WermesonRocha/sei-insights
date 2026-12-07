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
