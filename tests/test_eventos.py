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
