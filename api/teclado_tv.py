# api/teclado_tv.py — digitar no celular o que aparece no teclado da TV.
#
# A TV, com o teclado aberto, pergunta a cada ~1,5 s se chegou texto. O celular, na MESMA
# conta, vê que há uma TV esperando e envia o que a pessoa digita. Não há código nem QR: a
# conta é a chave, e um usuário nunca alcança a TV de outro.
#
# Fica em memória de propósito: vale por segundos e não interessa guardar o que foi digitado.

import threading
import time

VIVA_S = 8          # sem pergunta da TV por este tempo, o teclado é dado como fechado
TAMANHO_MAXIMO = 200
MAX_CAIXAS = 2000


class TecladosTV:
    def __init__(self, agora=time.time):
        self._agora = agora
        self._caixas: dict = {}
        self._trava = threading.Lock()

    def _viva(self, usuario: str):
        caixa = self._caixas.get(usuario)
        return caixa if caixa and self._agora() - caixa["visto"] < VIVA_S else None

    def esperar(self, usuario: str, sessao: str, titulo: str = "", atual: str = "") -> dict:
        """A TV avisa que o teclado está aberto e recebe o último texto enviado.

        `sessao` muda a cada abertura: texto enviado para um teclado não cai no seguinte.
        `atual` é o que já está escrito na TV, para o celular continuar dali.
        """
        with self._trava:
            caixa = self._caixas.get(usuario)
            if not caixa or caixa["sessao"] != sessao:
                if len(self._caixas) >= MAX_CAIXAS:
                    agora = self._agora()
                    for u in [u for u, c in self._caixas.items() if agora - c["visto"] >= VIVA_S]:
                        del self._caixas[u]
                caixa = {"sessao": sessao, "texto": atual[:TAMANHO_MAXIMO], "seq": 0, "confirmar": False}
                self._caixas[usuario] = caixa
            caixa["visto"] = self._agora()
            caixa["titulo"] = titulo[:60]
            return {"texto": caixa["texto"], "seq": caixa["seq"], "confirmar": caixa["confirmar"]}

    def estado(self, usuario: str) -> dict:
        """O que o celular vê: há TV esperando? Com que título e texto?"""
        with self._trava:
            caixa = self._viva(usuario)
            if not caixa:
                return {"aberto": False}
            return {"aberto": True, "titulo": caixa["titulo"], "sessao": caixa["sessao"], "texto": caixa["texto"]}

    def enviar(self, usuario: str, sessao: str, texto: str, seq: int, confirmar: bool) -> bool:
        """False se aquele teclado não está mais aberto. `seq` descarta envios fora de ordem."""
        with self._trava:
            caixa = self._viva(usuario)
            if not caixa or caixa["sessao"] != sessao:
                return False
            if seq > caixa["seq"]:
                caixa.update(texto=texto[:TAMANHO_MAXIMO], seq=seq, confirmar=bool(confirmar))
            return True
