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
