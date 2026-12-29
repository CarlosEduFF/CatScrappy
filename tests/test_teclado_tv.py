"""Digitar no celular o que vai para o teclado da TV: regras do módulo e rotas."""

import unittest
from unittest import mock

from fastapi.testclient import TestClient

from api import main, supabase_client, teclado_tv


class Relogio:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class ModuloTest(unittest.TestCase):
    def setUp(self):
        self.relogio = Relogio()
        self.t = teclado_tv.TecladosTV(agora=self.relogio)

    def test_texto_do_celular_chega_na_tv(self):
        self.assertEqual(self.t.esperar("u", "s1", "Buscar")["seq"], 0)
        self.assertTrue(self.t.enviar("u", "s1", "matrix", 10, False))
        self.assertEqual(self.t.esperar("u", "s1", "Buscar"), {"texto": "matrix", "seq": 10, "confirmar": False})

    def test_envio_atrasado_nao_apaga_o_mais_novo(self):
        self.t.esperar("u", "s1")
        self.t.enviar("u", "s1", "matrix", 20, True)
        self.t.enviar("u", "s1", "matr", 10, False)
        self.assertEqual(self.t.esperar("u", "s1")["texto"], "matrix")

    def test_teclado_fechado_ou_de_outra_abertura_recusa(self):
        self.assertFalse(self.t.enviar("u", "s1", "x", 1, False))
        self.t.esperar("u", "s1")
        self.assertFalse(self.t.enviar("u", "velha", "x", 1, False))
        self.relogio.t += teclado_tv.VIVA_S
        self.assertFalse(self.t.enviar("u", "s1", "x", 1, False))
        self.assertEqual(self.t.estado("u"), {"aberto": False})

    def test_nova_abertura_nao_herda_texto(self):
        self.t.esperar("u", "s1")
        self.t.enviar("u", "s1", "antigo", 5, True)
        self.assertEqual(self.t.esperar("u", "s2"), {"texto": "", "seq": 0, "confirmar": False})

    def test_um_usuario_nao_alcanca_a_tv_de_outro(self):
        self.t.esperar("ana", "s1")
        self.assertEqual(self.t.estado("bia"), {"aberto": False})
        self.assertFalse(self.t.enviar("bia", "s1", "x", 1, False))


class RotasTest(unittest.TestCase):
    def setUp(self):
        main._teclados = teclado_tv.TecladosTV()
        usuarios = {"T-ana": {"id": "ana"}, "T-bia": {"id": "bia"}}

        def do_token(token):
            if token not in usuarios:
                raise supabase_client.SupabaseError(401, "inválido")
            return usuarios[token]

        for alvo, valor in (("configurado", lambda: True), ("usuario_do_token", do_token)):
            p = mock.patch.object(supabase_client, alvo, valor)
            p.start()
            self.addCleanup(p.stop)
        self.api = TestClient(main.app)

    def auth(self, quem):
        return {"Authorization": f"Bearer T-{quem}"}

    def test_fluxo_completo(self):
        self.api.post("/tv/teclado/esperar", json={"sessao": "s1", "titulo": "Buscar"}, headers=self.auth("ana"))
        estado = self.api.get("/tv/teclado", headers=self.auth("ana")).json()
        self.assertEqual((estado["aberto"], estado["titulo"], estado["sessao"]), (True, "Buscar", "s1"))
        r = self.api.post("/tv/teclado", json={"sessao": "s1", "texto": "duna", "seq": 1, "confirmar": True}, headers=self.auth("ana"))
        self.assertEqual(r.status_code, 200)
        r = self.api.post("/tv/teclado/esperar", json={"sessao": "s1"}, headers=self.auth("ana"))
        self.assertEqual(r.json(), {"texto": "duna", "seq": 1, "confirmar": True})

    def test_sem_login_e_tv_fechada(self):
        self.assertEqual(self.api.get("/tv/teclado").status_code, 401)
        r = self.api.post("/tv/teclado", json={"sessao": "s1", "texto": "x", "seq": 1}, headers=self.auth("bia"))
        self.assertEqual(r.status_code, 409)
