# api/main.py

"""Backend HTTP mínimo para o app mobile (validação no Render).

Reaproveita a camada de scraping HTTP-pura (TopAnimes, AnimesDrive). O
objetivo desta primeira versão é validar se, de dentro de um datacenter,
os sites de anime respondem — o maior risco do projeto. Devolve a URL do
vídeo; quem toca/baixa é o celular.

Rodar local:   uvicorn api.main:app --reload
Rodar Render:  uvicorn api.main:app --host 0.0.0.0 --port $PORT
"""

import ipaddress
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from fastapi import Body, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse

from api import pareamento, supabase_client, teclado_tv

from app.scrapers.animefire_scraper import AnimeFireScraper
from app.scrapers.animesdrive_scraper import AnimesDriveScraper
from app.scrapers.animesonline_scraper import AnimesOnlineScraper
from app.scrapers.base_scraper import UA
from app.scrapers.sushianimes_scraper import SushiAnimesScraper
from app.scrapers.mangadex_scraper import MangaDexScraper
from app.scrapers import mangaplus_scraper
from app.scrapers.mangalivre_scraper import MangaLivreScraper
from app.scrapers.mugiwaras_scraper import MugiwarasScraper
from app.scrapers.topanimes_scraper import TopAnimesScraper

# Só os scrapers HTTP-puros: o Goyabu depende de Playwright (pesado e frágil
# no free tier) e o player dele nem toca fora do navegador.
SCRAPERS = {
    "topanimes": TopAnimesScraper,
    "animesdrive": AnimesDriveScraper,
    "animefire": AnimeFireScraper,
    "animesonline": AnimesOnlineScraper,
    "sushianimes": SushiAnimesScraper,
}

app = FastAPI(title="CatScrappy API", version="0.1.0")

# O app mobile roda de origens variadas; libera CORS (a API não é sensível).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    # PUT é usado por /perfil; sem ele o preflight do navegador barraria a
    # edição de nome. (O app mobile não faz preflight, por isso passava.)
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["*"],
    # allow_credentials fica desligado de propósito: com allow_origins=["*"]
    # a combinação seria recusada pelos navegadores — e a API usa Bearer
    # token no header, não cookies.
    allow_credentials=False,
)


def _get_scraper(site: str):
    classe = SCRAPERS.get(site)
    if not classe:
        raise HTTPException(
            status_code=404,
            detail=f"Site '{site}' desconhecido. Use: {', '.join(SCRAPERS)}",
        )
    return classe()


# As chamadas de scraping são bloqueantes (urllib) e podem demorar; roda em
# thread pra não travar o event loop com poucas requisições simultâneas.
_pool = ThreadPoolExecutor(max_workers=8)


async def _run(func, *args):
    import asyncio
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(_pool, func, *args)
    except (HTTPException, supabase_client.SupabaseError):
        # Erros já tipados (Supabase, ou HTTPException levantada dentro da
        # função) são tratados pelo chamador — não vira um 502 genérico.
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Falha no scraping: {e}")


@app.api_route("/healthz", methods=["GET", "HEAD"])
@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def health():
    """Health check leve do Render (e alvo do ping externo).

    Responde na hora, sem tocar em nenhum site: se ele fizesse scraping, o
    Render estouraria o timeout, daria a API como doente e a reiniciaria.
    """
    return {"status": "ok"}


@app.get("/healthz/sites")
async def health_sites():
    """Verifica se cada site responde de onde a API está hospedada.

    Diagnóstico manual (lento, bate nos 5 sites): se 'ok' for False aqui,
    o IP do datacenter provavelmente está bloqueado pelo site.
    """
    resultado = {}
    for site, classe in SCRAPERS.items():
        scraper = classe()
        try:
            # Uma busca barata: se voltar sem exceção, o site está acessível.
            await _run(scraper.buscar_anime, "a")
            resultado[site] = {"ok": True}
        except HTTPException as e:
            resultado[site] = {"ok": False, "erro": e.detail}
        except Exception as e:
            resultado[site] = {"ok": False, "erro": str(e)}
    return {"sites": resultado}


@app.get("/sites")
async def sites():
    """Lista os sites disponíveis."""
    return {"sites": list(SCRAPERS)}


@app.get("/buscar")
async def buscar(
    site: str = Query(..., description="topanimes | animesdrive"),
    nome: str = Query(..., min_length=1, description="Nome do anime"),
):
    scraper = _get_scraper(site)
    animes = await _run(scraper.buscar_anime, nome)
    return {"resultados": [asdict(a) for a in animes]}


@app.get("/episodios")
async def episodios(
    site: str = Query(...),
    url: str = Query(..., description="url_detalhes do anime"),
):
    scraper = _get_scraper(site)
    eps = await _run(scraper.listar_episodios, url)
    return {"episodios": [asdict(e) for e in eps]}


@app.get("/extrair-video")
async def extrair_video(
    request: Request,
    site: str = Query(...),
    url: str = Query(..., description="url_pagina do episódio"),
):
    scraper = _get_scraper(site)
    video = await _run(scraper.extrair_url_video, url)
    if not video:
        raise HTTPException(
            status_code=404,
            detail="Nenhum vídeo disponível para este episódio.",
        )

    is_hls = ".m3u8" in video.split("?")[0]
    # HLS toca direto (200 sem cabeçalho especial). Já os arquivos MP4 diretos
    # (incvideo etc.) validam o User-Agent e recusam o player mobile, então
    # passam pelo /proxy, que reenvia os bytes com o UA de browser.
    if is_hls:
        url_player = video
    else:
        base = str(request.base_url).rstrip("/")
        url_player = f"{base}/proxy?url={urllib.parse.quote(video, safe='')}"
        # Alguns hosts (lightspeedst do animefire) exigem o Referer do site;
        # o scraper informa qual usar para o /proxy repassá-lo.
        referer = getattr(scraper, "referer_do_video", None)
        if referer:
            url_player += f"&referer={urllib.parse.quote(referer, safe='')}"

    return {"url_video": video, "url_player": url_player, "is_hls": is_hls}


# ----------------------------------------------------------------------
# MANGÁ — busca, capítulos e páginas.
# MangaDex tem API pública e estável; o Mugiwaras (Next.js) expõe a própria
# API JSON e serve as páginas de um CDN aberto. Ambos sem proxy.
# ----------------------------------------------------------------------
MANGA_SITES = {
    "mangadex": MangaDexScraper(idioma="pt-br"),
    "mugiwaras": MugiwarasScraper(),
    "mangalivre": MangaLivreScraper(),
}


def _get_manga_scraper(site: str):
    scraper = MANGA_SITES.get(site)
    if not scraper:
        raise HTTPException(
            status_code=404,
            detail=f"Site '{site}' desconhecido. Use: {', '.join(MANGA_SITES)}",
        )
    return scraper


@app.get("/manga/generos")
async def manga_generos(
    site: str = Query("mangadex", description="mangadex | mugiwaras"),
):
    """Gêneros que o site aceita filtrar (vazio se não suportar)."""
    scraper = _get_manga_scraper(site)
    generos = scraper.listar_generos() if hasattr(scraper, "listar_generos") else []
    return {"generos": generos}


@app.get("/manga/buscar")
async def manga_buscar(
    nome: str = Query("", description="Termo de busca (opcional se houver gênero)"),
    genero: str = Query("", description="Nome do gênero para filtrar (opcional)"),
    site: str = Query("mangadex", description="mangadex | mugiwaras"),
):
    if not nome and not genero:
        raise HTTPException(status_code=400, detail="Informe um termo ou um gênero.")
    scraper = _get_manga_scraper(site)
    # Só o MangaDex aceita gênero por enquanto; os demais ignoram o parâmetro.
    if genero and hasattr(scraper, "listar_generos"):
        mangas = await _run(scraper.buscar_manga, nome, genero)
    else:
        mangas = await _run(scraper.buscar_manga, nome)
    return {
        "resultados": [
            {"id": m.id, "titulo": m.titulo, "imagem": m.imagem, "sinopse": m.sinopse}
            for m in mangas
        ]
    }


@app.get("/manga/capitulos")
async def manga_capitulos(
    manga_id: str = Query(...),
    idioma: str = Query("pt-br", description="pt-br | en | es-la | ... | todos"),
    site: str = Query("mangadex", description="mangadex | mugiwaras"),
):
    scraper = _get_manga_scraper(site)
    caps = await _run(scraper.listar_capitulos, manga_id, idioma)
    return {
        "capitulos": [
            {
                "id": c.id,
                "numero": c.numero,
                "titulo": c.titulo,
                "paginas": c.paginas,
                "idioma": c.idioma,
                "externo_url": getattr(c, "externo_url", ""),
            }
            for c in caps
        ]
    }


@app.get("/manga/paginas")
async def manga_paginas(
    capitulo_id: str = Query(...),
    site: str = Query("mangadex", description="mangadex | mugiwaras"),
):
    """URLs das imagens de um capítulo.

    Tanto o CDN do MangaDex quanto o do Mugiwaras servem as imagens sem
    Referer, então o app pode baixá-las diretamente, sem passar pelo proxy.
    """
    scraper = _get_manga_scraper(site)
    urls = await _run(scraper.obter_paginas, capitulo_id)
    return {"paginas": urls}


@app.get("/manga/mangaplus-img")
async def mangaplus_img(
    url: str = Query(..., description="URL da imagem cifrada no CDN do Manga Plus"),
    key: str = Query("", description="Chave XOR (hex) para decifrar; vazia = imagem crua"),
):
    """Baixa e DECIFRA uma página do Manga Plus, servindo o JPEG pronto.

    O Manga Plus é raspado no celular (mobile/src/mangaplus.js), mas suas
    páginas vêm cifradas com XOR e o fluxo de download/leitura do app só sabe
    consumir URLs de imagem diretas. Então o obterPaginas do celular aponta
    para cá: esta rota decifra e devolve a imagem, e o app trata como uma URL
    normal. Ver app/scrapers/mangaplus_scraper.py.
    """
    # Mesma exposição do /proxy: a URL vem do cliente e é buscada pelo
    # servidor, então precisa da mesma checagem contra SSRF.
    _validar_url_externa(url)
    try:
        conteudo, content_type = await _run(
            mangaplus_scraper.baixar_pagina_decifrada, url, key
        )
    except ValueError:
        # chave hex inválida
        raise HTTPException(status_code=400, detail="Chave de imagem inválida.")
    return Response(content=conteudo, media_type=content_type)


def _validar_url_externa(url: str) -> str:
    """Recusa URLs que não sejam http(s) para um host público.

    /proxy e /manga/mangaplus-img recebem a URL do cliente e a buscam a partir
    do servidor — sem esta checagem viram um SSRF: `file:///etc/passwd` leria
    arquivos locais, e `http://169.254.169.254/...` alcançaria os metadados da
    cloud (credenciais). Só http/https e destinos que não resolvam para
    endereços privados/loopback passam.
    """
    try:
        partes = urllib.parse.urlparse(url)
    except ValueError:
        raise HTTPException(status_code=400, detail="URL inválida.")

    if partes.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="URL inválida.")
    if not partes.hostname:
        raise HTTPException(status_code=400, detail="URL inválida.")

    # Resolve o nome e checa TODOS os endereços: um domínio controlado pelo
    # atacante pode apontar para 127.0.0.1 ou para a rede interna.
    try:
        infos = socket.getaddrinfo(partes.hostname, None)
    except socket.gaierror:
        raise HTTPException(status_code=400, detail="Host não encontrado.")

    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise HTTPException(status_code=400, detail="Destino não permitido.")

    return url


@app.get("/proxy")
def proxy(
    request: Request,
    url: str = Query(..., description="URL do vídeo a repassar"),
    referer: str = Query(None, description="Referer a enviar ao host (quando exigido)"),
):
    """Repassa (stream) o vídeo com User-Agent de browser.

    Os hosts de MP4 (incvideo etc.) recusam requisições sem um UA de
    navegador conhecido. Este proxy fica no meio: envia o UA correto e o
    header Range recebido do player, e devolve os bytes conforme chegam —
    sem baixar o arquivo inteiro no servidor. Assim o player mobile pode
    dar seek e stream normalmente.
    """
    # Por padrão não envia Referer: os hosts de MP4 (incvideo) devolvem 403
    # quando recebem um. Já outros (lightspeedst do animefire) fazem o
    # oposto e exigem o Referer — nesses o scraper o informa via ?referer=.
    _validar_url_externa(url)

    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header

    try:
        upstream = urllib.request.urlopen(
            urllib.request.Request(url, headers=headers), timeout=30
        )
    except urllib.error.HTTPError as e:
        raise HTTPException(status_code=e.code, detail=f"Origem retornou {e.code}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Falha ao acessar o vídeo: {e}")

    # Repassa os cabeçalhos relevantes para o player (tipo, tamanho, ranges).
    passar = {}
    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        valor = upstream.headers.get(h)
        if valor:
            passar[h] = valor
    # 206 se a origem devolveu um trecho (Range), senão 200.
    status = upstream.status if upstream.status in (200, 206) else 200

    def gerar():
        try:
            while True:
                bloco = upstream.read(256 * 1024)
                if not bloco:
                    break
                yield bloco
        finally:
            upstream.close()

    return StreamingResponse(gerar(), status_code=status, headers=passar)


# ----------------------------------------------------------------------
# CONTAS E FAVORITOS — via Supabase (auth + tabela favoritos).
# A chave secreta fica só no servidor (variável de ambiente); o app nunca
# a vê. Cada rota de favorito valida o token do usuário e opera só sobre os
# favoritos dele. Ver api/supabase_client.py.
# ----------------------------------------------------------------------
# Comprimento mínimo de senha (o padrão do Supabase é 6). Aumentar aqui exige
# aumentar junto em Authentication > Policies no painel, senão o Supabase
# continuaria aceitando senhas menores criadas por outros caminhos.
_SENHA_MIN = 6


def _exige_supabase():
    if not supabase_client.configurado():
        raise HTTPException(
            status_code=503,
            detail="Contas indisponíveis: Supabase não configurado no servidor.",
        )


# Respostas do Supabase que significam "token inválido/vencido/sessão encerrada".
# (Expirado costuma vir 403 bad_jwt; sessão revogada, 401/403/400.)
_STATUS_AUTH = (400, 401, 403)


def _usuario_atual(authorization: str) -> dict:
    """Extrai e valida o token 'Bearer <token>' do header Authorization."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Faça login para continuar.")
    token = authorization.split(" ", 1)[1].strip()
    try:
        usuario = supabase_client.usuario_do_token(token)
    except supabase_client.SupabaseError as e:
        # SÓ falha de autenticação vira 401. Supabase fora do ar, lento ou rede caída (502/5xx),
        # e limite de requisições (429), NÃO provam que a sessão expirou: virar 401 fazia o app
        # gastar o refresh_token à toa e, se a renovação também falhasse, deixava a pessoa
        # "logada, mas sem favoritos". Aqui o app recebe 503 e sabe que deve tentar de novo.
        if e.status in _STATUS_AUTH:
            raise HTTPException(status_code=401, detail="Sessão expirada. Entre novamente.")
        raise HTTPException(status_code=503, detail="Serviço de contas indisponível agora. Tente de novo em instantes.")
    if not usuario.get("id"):
        raise HTTPException(status_code=401, detail="Sessão inválida.")
    return usuario


@app.post("/auth/signup")
async def auth_signup(dados: dict = Body(...)):
    _exige_supabase()
    email = (dados.get("email") or "").strip()
    senha = dados.get("senha") or dados.get("password") or ""
    nome = (dados.get("nome") or "").strip()
    if not email or not senha:
        raise HTTPException(status_code=400, detail="Informe e-mail e senha.")
    # Mínimo do próprio Supabase; validar aqui dá uma mensagem em português
    # em vez do erro cru em inglês vindo do provedor.
    if len(senha) < _SENHA_MIN:
        raise HTTPException(
            status_code=400,
            detail=f"A senha precisa ter pelo menos {_SENHA_MIN} caracteres.",
        )
    try:
        resp = await _run(supabase_client.signup, email, senha, nome)
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    # Se a confirmação de e-mail estiver desligada, o signup já traz o token.
    precisa_confirmar = not resp.get("access_token")
    return {
        "access_token": resp.get("access_token"),
        "refresh_token": resp.get("refresh_token"),
        "usuario": resp.get("user") or resp,
        "precisa_confirmar_email": precisa_confirmar,
    }


@app.post("/auth/login")
async def auth_login(dados: dict = Body(...)):
    _exige_supabase()
    email = (dados.get("email") or "").strip()
    senha = dados.get("senha") or dados.get("password") or ""
    if not email or not senha:
        raise HTTPException(status_code=400, detail="Informe e-mail e senha.")
    try:
        resp = await _run(supabase_client.login, email, senha)
    except supabase_client.SupabaseError as e:
        # Distingue "e-mail não confirmado" de "senha errada" (ambos vêm como
        # HTTP 400) pelo error_code, para dar uma mensagem útil ao usuário.
        if e.codigo == "email_not_confirmed":
            raise HTTPException(
                status_code=403,
                detail="Confirme seu e-mail antes de entrar. Verifique sua caixa de entrada (e o spam).",
            )
        if e.codigo == "invalid_credentials" or e.status == 400:
            raise HTTPException(status_code=401, detail="E-mail ou senha incorretos.")
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {
        "access_token": resp.get("access_token"),
        "refresh_token": resp.get("refresh_token"),
        "usuario": resp.get("user"),
    }


@app.post("/auth/recuperar-senha")
async def auth_recuperar_senha(dados: dict = Body(...)):
    """Envia o e-mail de redefinição de senha.

    Responde 200 mesmo quando o e-mail não tem conta: revelar a diferença
    permitiria descobrir quais endereços estão cadastrados.
    """
    _exige_supabase()
    email = (dados.get("email") or "").strip()
    if not email:
        raise HTTPException(status_code=400, detail="Informe o e-mail.")
    try:
        await _run(supabase_client.recuperar_senha, email)
    except supabase_client.SupabaseError as e:
        # 429 (limite de envios) é útil para o usuário saber que deve esperar;
        # os demais erros viram sucesso silencioso, para não vazar quem existe.
        if e.status == 429:
            raise HTTPException(
                status_code=429,
                detail="Muitas tentativas. Aguarde alguns minutos.",
            )
    return {
        "ok": True,
        "mensagem": "Se houver uma conta com este e-mail, o link de "
                    "redefinição foi enviado.",
    }


@app.post("/auth/refresh")
async def auth_refresh(dados: dict = Body(...)):
    """Renova a sessão a partir do refresh_token.

    O access_token expira em 1h; sem isto o app pediria login a cada vez que
    o usuário voltasse depois desse prazo. O refresh_token é de uso único, e
    a resposta traz o próximo — o app precisa guardar os dois de novo.
    """
    _exige_supabase()
    refresh_token = (dados.get("refresh_token") or "").strip()
    if not refresh_token:
        raise HTTPException(status_code=400, detail="Informe o refresh_token.")
    try:
        resp = await _run(supabase_client.renovar_sessao, refresh_token)
    except supabase_client.SupabaseError as e:
        # Refresh inválido/já usado: o app deve tratar como sessão encerrada.
        if e.status in (400, 401, 403):
            raise HTTPException(status_code=401, detail="Sessão expirada.")
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {
        "access_token": resp.get("access_token"),
        "refresh_token": resp.get("refresh_token"),
        "usuario": resp.get("user"),
    }


@app.get("/favoritos")
async def favoritos_listar(authorization: str = Header(None)):
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    try:
        itens = await _run(supabase_client.listar_favoritos, usuario["id"])
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"favoritos": itens}


@app.post("/favoritos")
async def favoritos_adicionar(dados: dict = Body(...), authorization: str = Header(None)):
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    for campo in ("tipo", "site", "item_id", "titulo"):
        if not dados.get(campo):
            raise HTTPException(status_code=400, detail=f"Campo '{campo}' é obrigatório.")
    try:
        fav = await _run(supabase_client.adicionar_favorito, usuario["id"], dados)
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"favorito": fav}


@app.delete("/favoritos")
async def favoritos_remover(
    tipo: str = Query(...),
    site: str = Query(...),
    item_id: str = Query(...),
    authorization: str = Header(None),
):
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    try:
        await _run(
            supabase_client.remover_favorito, usuario["id"], tipo, site, item_id
        )
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"removido": True}


# ----------------------------------------------------------------------
# HISTÓRICO — episódios/capítulos já vistos, por série. Mesmo esquema de auth
# e validação dos favoritos. Ver api/schema_historico.sql para a tabela.
# ----------------------------------------------------------------------
@app.get("/historico")
async def historico_listar(
    tipo: str = Query(...),
    site: str = Query(...),
    item_id: str = Query(..., description="id/URL da série ou mangá"),
    authorization: str = Header(None),
):
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    try:
        itens = await _run(
            supabase_client.listar_historico, usuario["id"], tipo, site, item_id
        )
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"historico": itens}


@app.post("/historico")
async def historico_marcar(dados: dict = Body(...), authorization: str = Header(None)):
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    for campo in ("tipo", "site", "item_id", "episodio_id"):
        if not dados.get(campo):
            raise HTTPException(status_code=400, detail=f"Campo '{campo}' é obrigatório.")
    try:
        item = await _run(supabase_client.marcar_visto, usuario["id"], dados)
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"visto": item}


@app.delete("/historico")
async def historico_desmarcar(
    tipo: str = Query(...),
    site: str = Query(...),
    item_id: str = Query(...),
    episodio_id: str = Query(...),
    authorization: str = Header(None),
):
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    try:
        await _run(
            supabase_client.desmarcar_visto,
            usuario["id"], tipo, site, item_id, episodio_id,
        )
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"removido": True}


# ----------------------------------------------------------------------
# PERFIL — nome e foto (avatar) do usuário. Nome vai no user_metadata;
# a foto é enviada ao bucket 'avatares' do Supabase Storage.
# ----------------------------------------------------------------------
def _token_do_header(authorization: str) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Faça login para continuar.")
    return authorization.split(" ", 1)[1].strip()


@app.put("/perfil")
async def perfil_atualizar(dados: dict = Body(...), authorization: str = Header(None)):
    _exige_supabase()
    token = _token_do_header(authorization)
    _usuario_atual(authorization)  # valida o token antes de escrever
    nome = dados.get("nome")
    try:
        usuario = await _run(supabase_client.atualizar_perfil, token, nome, None)
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"usuario": usuario}


# Limite de tamanho da foto (evita abusar do storage do plano free).
_MAX_AVATAR_BYTES = 5 * 1024 * 1024  # 5 MB
_TIPOS_AVATAR = {"image/jpeg", "image/png", "image/webp"}


@app.post("/perfil/avatar")
async def perfil_avatar(
    request: Request,
    authorization: str = Header(None),
    content_type: str = Header(None),
):
    """Recebe a imagem como corpo binário puro (não multipart).

    O tipo vem no header Content-Type e os bytes no corpo. Evita a dependência
    'python-multipart' (que o UploadFile/File exigiria), mantendo a API de pé
    mesmo em ambientes onde esse pacote não foi instalado.
    """
    _exige_supabase()
    token = _token_do_header(authorization)
    usuario = _usuario_atual(authorization)

    content_type = (content_type or "").split(";")[0].strip().lower()
    if content_type not in _TIPOS_AVATAR:
        raise HTTPException(status_code=400, detail="Envie uma imagem JPG, PNG ou WEBP.")
    conteudo = await request.body()
    if not conteudo:
        raise HTTPException(status_code=400, detail="Nenhuma imagem recebida.")
    if len(conteudo) > _MAX_AVATAR_BYTES:
        raise HTTPException(status_code=400, detail="A imagem é muito grande (máx. 5 MB).")

    try:
        # 1) sobe a imagem e obtém a URL pública
        url = await _run(
            supabase_client.upload_avatar, usuario["id"], conteudo, content_type
        )
        # 2) grava a URL no perfil do usuário
        atualizado = await _run(supabase_client.atualizar_perfil, token, None, url)
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"avatar_url": url, "usuario": atualizado}


# ----------------------------------------------------------------------
# FONTES — endereço (domínio) de cada site, definido pelo admin no app
#
# Os sites trocam de domínio com frequência. O app guarda o endereço de fábrica
# no código e usa o que vier daqui por cima, sem precisar de novo build.
# A leitura é pública; escrever exige ser admin: app_metadata.admin = true (ou
# nivel = "admin") na conta do Supabase. Opcionalmente, e-mail CONFIRMADO em
# ADMIN_EMAILS (variável de ambiente no Render, separada por vírgula).
# ----------------------------------------------------------------------
_SITE_ID = re.compile(r"^[a-z0-9_-]{1,40}$")


def _admins() -> set:
    bruto = os.environ.get("ADMIN_EMAILS", "")
    return {e.strip().lower() for e in bruto.split(",") if e.strip()}


def _eh_admin(usuario: dict) -> bool:
    # Mesma convenção do acesso seinen: app_metadata só é gravado pelo painel/
    # service-role do Supabase, o usuário não consegue editar.
    meta = usuario.get("app_metadata") or {}
    if meta.get("admin") is True or meta.get("nivel") == "admin":
        return True
    # Alternativa opcional por variável de ambiente. Exige e-mail confirmado:
    # sem isso, quem cadastrasse o e-mail do admin antes de confirmá-lo
    # herdaria o acesso.
    email = (usuario.get("email") or "").lower()
    return bool(usuario.get("email_confirmed_at")) and email in _admins()


def _admin_atual(authorization: str) -> dict:
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    if not _eh_admin(usuario):
        raise HTTPException(status_code=403, detail="Acesso restrito a administradores.")
    return usuario


def _origem_https(url: str) -> str:
    """Reduz a URL à origem https://host. Recusa IP, porta e credenciais.

    O servidor não acessa esse endereço (quem acessa é o app), então não há
    SSRF aqui; a checagem evita lixo e apontar o app para a rede local.
    """
    try:
        partes = urllib.parse.urlparse((url or "").strip())
        host = (partes.hostname or "").lower()
        porta = partes.port
    except ValueError:
        raise HTTPException(status_code=400, detail="Endereço inválido.")
    if (partes.scheme != "https" or "." not in host or partes.username
            or partes.password or porta):
        raise HTTPException(status_code=400, detail="Use um endereço https://site.com válido.")
    try:
        ipaddress.ip_address(host)
        raise HTTPException(status_code=400, detail="Use um nome de domínio, não um IP.")
    except ValueError:
        pass
    if host.rsplit(".", 1)[-1] in ("local", "localhost", "internal", "lan"):
        raise HTTPException(status_code=400, detail="Destino não permitido.")
    return f"https://{host}"


@app.get("/fontes/dominios")
async def fontes_dominios():
    """Endereços personalizados { site: url }. Público: o app lê ao abrir."""
    if not supabase_client.configurado():
        return {"dominios": {}}
    try:
        dominios = await _run(supabase_client.listar_dominios)
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"dominios": dominios}


@app.get("/admin/eu")
async def admin_eu(authorization: str = Header(None)):
    _exige_supabase()
    return {"admin": _eh_admin(_usuario_atual(authorization))}


@app.put("/admin/fontes/{site}")
async def admin_fonte_salvar(
    site: str, dados: dict = Body(...), authorization: str = Header(None)
):
    usuario = _admin_atual(authorization)
    if not _SITE_ID.match(site):
        raise HTTPException(status_code=400, detail="Fonte inválida.")
    url = _origem_https(dados.get("url", ""))
    try:
        await _run(supabase_client.salvar_dominio, site, url, usuario.get("email", ""))
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"site": site, "url": url}


@app.delete("/admin/fontes/{site}")
async def admin_fonte_restaurar(site: str, authorization: str = Header(None)):
    _admin_atual(authorization)
    if not _SITE_ID.match(site):
        raise HTTPException(status_code=400, detail="Fonte inválida.")
    try:
        await _run(supabase_client.apagar_dominio, site)
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"removido": True}


@app.post("/admin/fontes/pendentes")
async def admin_pendente_registrar(
    dados: dict = Body(...), authorization: str = Header(None)
):
    """Registra um site sem scraper (ou com scraper quebrado) para implementar."""
    usuario = _admin_atual(authorization)
    url = _origem_https(dados.get("url", ""))
    nota = str(dados.get("nota", ""))[:500]
    host = urllib.parse.urlparse(url).hostname
    try:
        item = await _run(
            supabase_client.registrar_pendente, host, url, nota, usuario.get("email", "")
        )
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"pendente": item}


@app.get("/admin/fontes/pendentes")
async def admin_pendentes(authorization: str = Header(None)):
    _admin_atual(authorization)
    try:
        pendentes = await _run(supabase_client.listar_pendentes)
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    return {"pendentes": pendentes}


# ----------------------------------------------------------------------
# PAREAMENTO — entrar na TV sem digitar senha (ver api/pareamento.py)
# ----------------------------------------------------------------------
_pareamentos = pareamento.Pareamentos()
_limite_inicio = pareamento.Limitador(10, 600)       # códigos pedidos por IP
_limite_consulta = pareamento.Limitador(900, 600)    # consultas da TV por IP (1 a cada 3 s = 200 por 10 min)
_limite_codigo = pareamento.Limitador(10, 600)       # códigos ERRADOS por usuário: ninguém adivinha um


def _ip(request: Request) -> str:
    encaminhado = request.headers.get("x-forwarded-for", "")
    return (encaminhado.split(",")[0].strip() or (request.client.host if request.client else "?"))


def _muitas_tentativas():
    return HTTPException(status_code=429, detail="Muitas tentativas. Tente de novo em alguns minutos.")


@app.post("/auth/dispositivo")
async def dispositivo_iniciar(request: Request, dados: dict = Body(default={})):
    """A TV pede um código para mostrar (e um segredo só dela para acompanhar o pareamento)."""
    _exige_supabase()
    try:
        _limite_inicio.registrar(_ip(request))
        return _pareamentos.iniciar(str(dados.get("nome", "")))
    except pareamento.LimiteExcedido:
        raise _muitas_tentativas()


@app.post("/auth/dispositivo/consultar")
async def dispositivo_consultar(request: Request, dados: dict = Body(...)):
    """A TV pergunta se já foi aprovada. A sessão sai daqui UMA vez e o pareamento some."""
    try:
        _limite_consulta.registrar(_ip(request))
    except pareamento.LimiteExcedido:
        raise _muitas_tentativas()
    return _pareamentos.consultar(str(dados.get("segredo", "")))


def _codigo_valido(usuario: dict, codigo: str) -> dict:
    """Confere o código digitado/escaneado no celular; erros gastam as tentativas do usuário."""
    chave = usuario["id"]
    if _limite_codigo.excedido(chave):
        raise _muitas_tentativas()
    info = _pareamentos.info(codigo)
    if info is None:
        _limite_codigo.registrar(chave)
        raise HTTPException(status_code=404, detail="Código inválido ou expirado. Peça outro na TV.")
    return info


@app.get("/auth/dispositivo/{codigo}")
async def dispositivo_info(codigo: str, authorization: str = Header(None)):
    """O celular mostra 'Autorizar <TV> a entrar na sua conta?' antes de confirmar."""
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    return _codigo_valido(usuario, codigo)


@app.post("/auth/dispositivo/aprovar")
async def dispositivo_aprovar(dados: dict = Body(...), authorization: str = Header(None)):
    """Quem está logado no celular autoriza a TV: ela recebe uma sessão NOVA desta conta."""
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    codigo = str(dados.get("codigo", ""))
    info = _codigo_valido(usuario, codigo)
    if not usuario.get("email"):
        raise HTTPException(status_code=400, detail="Esta conta não tem e-mail para parear.")
    try:
        sessao = await _run(supabase_client.criar_sessao_para, usuario["email"])
    except supabase_client.SupabaseError as e:
        raise HTTPException(status_code=e.status, detail=e.mensagem)
    entregue = _pareamentos.aprovar(codigo, {
        "access_token": sessao.get("access_token"),
        "refresh_token": sessao.get("refresh_token"),
        "usuario": sessao.get("user"),
    })
    if not entregue:  # outro celular aprovou primeiro, ou expirou durante a criação
        raise HTTPException(status_code=410, detail="Este código já foi usado ou expirou.")
    return {"ok": True, "nome": info["nome"]}


# ----------------------------------------------------------------------
# TECLADO DA TV — digitar no celular (ver api/teclado_tv.py)
# ----------------------------------------------------------------------
_teclados = teclado_tv.TecladosTV()


# Rotas `def` (e não `async def`): validar o token é uma chamada bloqueante, e a TV pergunta
# com frequência — o FastAPI as roda fora do loop.
@app.post("/tv/teclado/esperar")
def teclado_esperar(dados: dict = Body(...), authorization: str = Header(None)):
    """A TV, com o teclado aberto, pergunta se chegou texto do celular."""
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    sessao = str(dados.get("sessao", ""))[:40]
    if not sessao:
        raise HTTPException(status_code=400, detail="Informe a sessão do teclado.")
    return _teclados.esperar(usuario["id"], sessao, str(dados.get("titulo", "")), str(dados.get("atual", "")))


@app.get("/tv/teclado")
def teclado_estado(authorization: str = Header(None)):
    """O celular pergunta se há uma TV desta conta esperando texto."""
    _exige_supabase()
    return _teclados.estado(_usuario_atual(authorization)["id"])


@app.post("/tv/teclado")
def teclado_enviar(dados: dict = Body(...), authorization: str = Header(None)):
    """O celular manda o texto digitado para a TV."""
    _exige_supabase()
    usuario = _usuario_atual(authorization)
    try:
        seq = int(dados.get("seq", 0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Sequência inválida.")
    ok = _teclados.enviar(
        usuario["id"], str(dados.get("sessao", "")), str(dados.get("texto", "")), seq, bool(dados.get("confirmar")))
    if not ok:
        raise HTTPException(status_code=409, detail="O teclado da TV foi fechado. Abra-o de novo.")
    return {"ok": True}
