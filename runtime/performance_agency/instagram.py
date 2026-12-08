"""Publicação orgânica no Instagram (post, carrossel, Reel, Story) com autorização humana.

Fluxo:
  1. propor: os arquivos ficam presos pelo SHA-256 e ganham um endereço público fixo
     (<instagram_media_base_url>/<sha12>-<nome>), copiado para <instagram_media_dir> (pasta do site).
  2. o site é publicado (ex.: `vercel deploy --prod`) para que o Instagram consiga baixar as imagens.
  3. o humano autoriza ("CONFIRMO <id>" + nome).
  4. executar: confere o arquivo local E o arquivo público (mesmo SHA-256), confere a cota do dia,
     cria os contêineres na API, espera vídeos ficarem prontos e publica.

A API não coloca música da biblioteca nem figurinhas (enquete, link): isso continua sendo pelo app.
"""
import hashlib
import shutil
import time
import urllib.request
from pathlib import Path

KINDS = {"image": "post de foto", "carousel": "carrossel", "reel": "Reel", "story": "Story"}
# Objetivo orgânico de cada publicação e a chamada que a legenda precisa ter para servir a ele.
GOALS = {
    "engajamento": ("comentários, salvamentos e compartilhamentos",
                    ("comment", "tell us", "save", "share", "which one", " a or b", "tag ")),
    "seguidores": ("seguidores novos", ("follow",)),
    "alcance": ("alcance de quem ainda não segue", ()),
}
# O que cada objetivo mede depois de publicado (métricas de mídia da API do Instagram).
CONVERT_CALLS = ("dm ", "dm\"", "message us", "link in bio", "send us", "book ", "order ")
GOAL_METRICS = {
    "engajamento": ["reach", "comments", "saved", "shares", "total_interactions"],
    "seguidores": ["reach", "follows", "profile_visits"],
    "alcance": ["reach", "views", "shares"],
}
IMAGE_EXT = {".jpg", ".jpeg"}
VIDEO_EXT = {".mp4", ".mov"}
CAPTION_MAX = 2200
HASHTAGS_MAX = 30


class InstagramError(ValueError):
    pass


def _sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def public_name(sha: str, rel: str) -> str:
    return f"{sha[:12]}-{Path(rel).name.replace(' ', '-')}"


def bind(cfg, params: dict):
    """Valida a publicação e grava, para cada arquivo, o SHA-256 e o endereço público."""
    kind = params.get("kind")
    if kind not in KINDS:
        raise InstagramError(f"kind deve ser um de: {', '.join(KINDS)}.")
    if not cfg.instagram_user_id:
        raise InstagramError("instagram_user_id não configurado em agencia/config.json.")
    base = (cfg.instagram_media_base_url or "").rstrip("/")
    if not base.startswith("https://"):
        raise InstagramError("instagram_media_base_url (https) não configurado: o Instagram precisa baixar as imagens de um endereço público.")
    files = params.get("files") or []
    if kind == "carousel" and not 2 <= len(files) <= 10:
        raise InstagramError("Carrossel precisa de 2 a 10 arquivos.")
    if kind != "carousel" and len(files) != 1:
        raise InstagramError(f"{KINDS[kind]} leva exatamente 1 arquivo.")
    caption = params.get("caption", "")
    goal = params.get("goal")
    if goal not in GOALS:
        raise InstagramError(f"goal deve ser um de: {', '.join(GOALS)} (para que serve esta publicação).")
    calls = GOALS[goal][1]
    if calls and kind != "story" and not any(c in caption.lower() for c in calls):
        raise InstagramError(f"Objetivo '{goal}': a legenda precisa pedir isso ao público "
                             f"(ex.: {', '.join(c.strip() for c in calls[:3])}).")
    if kind != "story":
        first = caption.strip().splitlines()[0] if caption.strip() else ""
        if "?" not in first:
            raise InstagramError("A primeira linha da legenda (a única que aparece antes do 'mais') precisa ser uma "
                                 "pergunta ao público, não uma descrição. Ex.: 'Which one is yours? 👇'.")
        if not any(c in caption.lower() for c in CONVERT_CALLS):
            raise InstagramError("A legenda precisa de uma chamada de conversão (ex.: 'DM \"TABLE\" for price', "
                                 "'link in bio', 'message us').")
    if kind == "story" and caption:
        raise InstagramError("Story não tem legenda pela API.")
    if len(caption) > CAPTION_MAX:
        raise InstagramError(f"Legenda com {len(caption)} caracteres (máximo {CAPTION_MAX}).")
    if caption.count("#") > HASHTAGS_MAX:
        raise InstagramError(f"Mais de {HASHTAGS_MAX} hashtags.")
    ai = params.get("ai_generated", False)
    if not isinstance(ai, bool):
        raise InstagramError("ai_generated deve ser true ou false.")
    looks_ai = any("/ia/" in "/" + str(i if isinstance(i, str) else i.get("file", "")).replace("\\", "/")
                   for i in files)
    if looks_ai and not ai:
        raise InstagramError("Arquivos da pasta de IA: use \"ai_generated\": true (selo 'AI info' obrigatório na Meta).")
    bound = []
    for item in files:
        rel = item if isinstance(item, str) else item.get("file")
        path = (cfg.folder / rel).resolve()
        if cfg.folder.resolve() not in path.parents:
            raise InstagramError(f"Arquivo fora da pasta do cliente: {rel}")
        if not path.exists():
            raise InstagramError(f"Arquivo não encontrado: {rel}")
        ext = path.suffix.lower()
        if kind == "reel" and ext not in VIDEO_EXT:
            raise InstagramError("Reel precisa de um vídeo .mp4 ou .mov.")
        if kind in ("image", "carousel") and ext not in IMAGE_EXT:
            raise InstagramError(f"{rel}: a API do Instagram só aceita imagem JPEG (.jpg).")
        if kind == "story" and ext not in IMAGE_EXT | VIDEO_EXT:
            raise InstagramError("Story precisa de .jpg ou .mp4.")
        sha = _sha(path)
        bound.append({"file": rel, "sha256": sha, "url": f"{base}/{public_name(sha, rel)}",
                      "video": ext in VIDEO_EXT})
    params["files"] = bound
    if params.get("cover"):
        cover = (cfg.folder / params["cover"]).resolve()
        if cfg.folder.resolve() not in cover.parents or not cover.exists():
            raise InstagramError(f"Capa não encontrada na pasta do cliente: {params['cover']}")
        sha = _sha(cover)
        params["cover"] = {"file": params["cover"], "sha256": sha, "url": f"{base}/{public_name(sha, params['cover'])}"}


def stage(cfg, params: dict) -> list:
    """Copia os arquivos para a pasta pública do site (com o nome que o endereço espera)."""
    if not cfg.instagram_media_dir:
        raise InstagramError("instagram_media_dir não configurado em agencia/config.json.")
    out = (cfg.folder / cfg.instagram_media_dir)
    out.mkdir(parents=True, exist_ok=True)
    copied = []
    items = list(params["files"]) + ([params["cover"]] if isinstance(params.get("cover"), dict) else [])
    for f in items:
        dest = out / public_name(f["sha256"], f["file"])
        if not dest.exists():
            shutil.copy2(cfg.folder / f["file"], dest)
        copied.append(str(dest))
    return copied


def impact(params: dict, username: str = "") -> list:
    kind = params.get("kind", "?")
    n = len(params.get("files", []))
    who = f"@{username}" if username else "a conta do Instagram"
    goal = params.get("goal", "")
    lines = [f"Publica em {who} um {KINDS.get(kind, kind)}" + (f" com {n} imagens" if kind == "carousel" else "") +
             ": fica público na hora e aparece para os seguidores.",
             "Não gasta dinheiro (é publicação orgânica)."]
    if params.get("ai_generated"):
        lines.append("Sai com o selo \"Informações de IA\" (is_ai_generated) da Meta.")
    if goal in GOALS:
        lines.insert(1, f"Objetivo: {GOALS[goal][0]}. Medição depois de 24 h e 72 h: {', '.join(GOAL_METRICS[goal])}.")
    if kind == "reel":
        lines.append("Sai com o som do próprio arquivo: a música da biblioteca do Instagram só pode ser trocada depois, pelo app.")
    if kind == "story":
        lines.append("Story some em 24 h e sai sem figurinhas (enquete, link): estas só pelo app.")
    lines.append("Para tirar do ar, é preciso apagar pelo app do Instagram (a API não apaga posts).")
    return lines


def default_download(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "performance-agency"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def verify(cfg, params: dict, download=default_download):
    """O arquivo local e o arquivo público têm de ser exatamente os autorizados."""
    items = list(params["files"]) + ([params["cover"]] if isinstance(params.get("cover"), dict) else [])
    for f in items:
        if _sha(cfg.folder / f["file"]) != f["sha256"]:
            raise InstagramError(f"O arquivo {f['file']} mudou depois da autorização. Crie uma nova proposta.")
        try:
            data = download(f["url"])
        except Exception as e:
            raise InstagramError(f"O endereço público {f['url']} não abriu ({type(e).__name__}). "
                                 "Publique o site com a pasta de mídia antes de executar.") from None
        if hashlib.sha256(data).hexdigest() != f["sha256"]:
            raise InstagramError(f"O arquivo público {f['url']} não é o autorizado (SHA-256 diferente).")


def publish(cfg, meta, params: dict, partial: dict, wait_timeout: float = 600, sleep=time.sleep) -> dict:
    ig = cfg.instagram_user_id
    kind = params["kind"]
    caption = params.get("caption", "")
    ai = {"is_ai_generated": "true"} if params.get("ai_generated") else {}

    def container(f, **extra):
        p = dict(extra)
        if f["video"]:
            p.update(video_url=f["url"])
        else:
            p.update(image_url=f["url"])
        res = meta.ig_create_container(ig, p)
        cid = res.get("id", "<container>")
        partial.setdefault("containers", []).append(cid)
        if f["video"]:
            meta.ig_wait_container(cid, timeout=wait_timeout, sleep=sleep)
        return cid

    if kind == "carousel":
        children = [container(f, is_carousel_item="true") for f in params["files"]]
        res = meta.ig_create_container(ig, {"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption, **ai})
        creation = res.get("id", "<carousel>")
        partial.setdefault("containers", []).append(creation)
    elif kind == "reel":
        extra = {"media_type": "REELS", "caption": caption, **ai}
        if isinstance(params.get("cover"), dict):
            extra["cover_url"] = params["cover"]["url"]
        creation = container(params["files"][0], **extra)
    elif kind == "story":
        creation = container(params["files"][0], media_type="STORIES", **ai)
    else:
        creation = container(params["files"][0], caption=caption, **ai)
    published = meta.ig_publish(ig, creation)
    media_id = published.get("id", "<media>")
    link = meta.ig_permalink(media_id) if not meta.dry_run else ""
    return {"media_id": media_id, "permalink": link, "creation_id": creation}


def measure(meta, media_id: str, goal: str, kind: str) -> dict:
    """Lê as métricas do post conforme o objetivo. Métrica que a API não tiver para o formato vira None."""
    out = {}
    for m in GOAL_METRICS.get(goal, ["reach"]):
        try:
            out[m] = meta.ig_media_metric(media_id, m)
        except Exception:
            out[m] = None
    return out


def account_snapshot(meta, ig_id: str) -> dict:
    """Seguidores e publicações da conta: a linha de base para medir o crescimento."""
    d = meta.get(ig_id, "username,followers_count,media_count")
    return {"username": d.get("username"), "followers": d.get("followers_count"), "posts": d.get("media_count"),
            "at": time.strftime("%Y-%m-%d %H:%M")}
