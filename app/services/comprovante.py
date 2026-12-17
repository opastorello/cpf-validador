"""
Leitura de comprovante de Pix: nome e CPF de quem pagou e de quem recebeu.

Só lê e devolve — não consulta fonte nenhuma. O banco mascara o CPF
(***.879.820-**), e quem chama decide se usa o que saiu daqui numa busca.

O arquivo é processado em memória: nada vai para disco, e o log registra tipo,
tamanho e duração, nunca o conteúdo.
"""
import io
import logging
import re
import threading
import time
import unicodedata

from app.services.cpf import formatar, is_valido

log = logging.getLogger("comprovante")

MAX_PAGINAS = 3
MAX_PIXELS = 40_000_000


class ComprovanteErro(ValueError):
    """Comprovante que não dá para ler. A mensagem é exibida ao usuário."""


class FormatoNaoSuportado(ComprovanteErro):
    pass


class OcrIndisponivel(ComprovanteErro):
    """OCR é opcional (requirements-ocr.txt), como o PyTorch da fonte TRT3."""


# ── Extração: linhas de texto → partes ──────────────────────────────────────

# '…' é como o OCR costuma ler os três pontos de '•••'
_TROCAS = str.maketrans({"…": "***", "–": "-", "—": "-", "−": "-", "\u00a0": " "}
                        | dict.fromkeys("•●∙·∗＊×■█_#", "*"))

_COMPLETO = re.compile(r"(?<![\d.])(\d{3})\s?\.\s?(\d{3})\s?\.\s?(\d{3})\s?-\s?(\d{2})(?!\d)")
_MASCARADO = re.compile(
    r"(?<![\d*xX])((?:\d|[*xX]){3})\s?\.\s?((?:\d|[*xX]){3})\s?\.\s?((?:\d|[*xX]){3})\s?-\s?((?:\d|[*xX]){2})(?![\d*xX])")
# Os curingas são o que o OCR mais erra ('….879.820-', '+**.879.820-**'). O que
# identifica o CPF são os 6 dígitos do meio: sem outro grupo de dígitos antes
# (seria CPF inteiro, CNPJ ou valor) nem dígito depois do hífen.
_SO_O_MEIO = re.compile(r"(?<!\d)(?<!\d[.,])(\d{3})\s?[.,]\s?(\d{3})\s?-(?!\s?\d)")
_CNPJ = re.compile(r"\bcnpj\b|[\d*]{3}\s?/\s?[\d*]{4}\s?-\s?[\d*]{2}", re.I)

_PAPEL = re.compile(
    r"^(?:(?:dados|informacoes)\s+d[aeo]\s+)?(?:"
    r"(?P<pagador>quem (?:pagou|fez|enviou|transferiu)|pagador|origem|remetente|ordenante|de(?=\s*(?:[:\t]|$)))|"
    r"(?P<recebedor>quem (?:recebeu|recebe|vai receber)|recebedor|destino|destinatario|favorecido|beneficiario"
    r"|para(?=\s*(?:[:\t]|$)))"
    r")\b[^:\t]*(?:[:\t]\s*(?P<nome>.*))?$")
_ORIGEM_E_DESTINO = re.compile(r"^origem e destino\b")
_OUTRA_SECAO = re.compile(
    r"^(?:dados|informacoes|detalhes)\s+d[aeo]\s+(?:transacao|transferencia|pagamento|pix|operacao)\b")
_NOME = re.compile(
    r"^nome(?: completo| d[eo] (?P<papel>pagador|remetente|recebedor|favorecido|destinatario|beneficiario))?"
    r"(?:\s*[:\t]\s*|\s+|$)(?!(?:d[aeo]|fantasia|social)\b)(?P<nome>.*)$")


def _dobrar(txt: str) -> str:
    """Minúsculas sem acento, com o mesmo comprimento — os índices valem no original."""
    return "".join(unicodedata.normalize("NFD", c)[0].lower()[:1] or c for c in txt)


def _parece_nome(txt: str) -> str | None:
    """O texto, se puder ser nome de pessoa ou empresa. Ignora ícone lido como letra solta."""
    celulas = [c.strip() for c in txt.split("\t") if len(c.strip()) > 2]
    if len(celulas) != 1:
        return None
    nome = re.sub(r"\s+", " ", celulas[0])
    return nome if re.fullmatch(r"[^\W\d_][^\d_@:/*]{2,}", nome) else None


def _achar_cpf(linha: str, rotulado: bool) -> str | None:
    if m := _COMPLETO.search(linha):
        return formatar("".join(m.groups()))
    if m := _MASCARADO.search(linha):
        chars = re.sub(r"[xX]", "*", "".join(m.groups()))
        # 'xxx.xxx.xxx-xx' é modelo de preenchimento, não CPF de alguém
        return formatar(chars) if re.search(r"\d", chars) else None
    if (m := _SO_O_MEIO.search(linha)) and (rotulado or "*" in linha):
        return f"***.{m[1]}.{m[2]}-**"
    return None


def _compativel(mascara: str, cpf: str) -> bool:
    return all(m in ("*", c) for m, c in zip(mascara, cpf))


def extrair_partes(linhas: list[str]) -> list[dict]:
    """Acha quem pagou e quem recebeu nas linhas do comprovante.

    Não há modelo por banco. Os layouts se resumem a dois: seção por pessoa
    ("Dados de quem recebeu", "Destino", "Para") ou uma lista "Origem e destino"
    com as duas em sequência. Colunas na mesma linha vêm separadas por tab.

    Devolve `papel` ('pagador', 'recebedor' ou None), `nome` e `cpf` — None
    quando o comprovante não traz CPF, caso de empresa ou de banco que o omite.
    """
    partes: list[dict] = []
    atual: dict | None = None
    fila: list[str] = []          # papéis que faltam num "Origem e destino"
    chaves: list[str] = []        # CPFs inteiros do texto: a chave Pix pode ser um
    viu_secao = False
    rotulo = ""                   # rótulo cujo valor ficou na linha de baixo
    anterior = ""

    def parte(papel: str | None) -> dict:
        for p in partes:
            if papel and p["papel"] == papel:
                return p
        partes.append({"papel": papel, "nome": None, "cpf": None, "cnpj": False, "rotulado": False})
        return partes[-1]

    for bruta in linhas:
        linha = re.sub(r" +", " ", bruta.translate(_TROCAS)).strip()
        if not linha:
            continue
        chata = _dobrar(linha)
        pendente, rotulo = rotulo, ""

        chaves += [formatar(d) for d in ("".join(m) for m in _COMPLETO.findall(linha)) if is_valido(d)]
        if "chave" in chata or pendente == "chave":
            chaves += [formatar(d) for d in re.findall(r"(?<!\d)\d{11}(?!\d)", linha) if is_valido(d)]
            if re.fullmatch(r"chave(?: pix)?\s*:?", chata):
                rotulo = "chave"
            continue

        if _ORIGEM_E_DESTINO.match(chata):
            viu_secao, fila = True, ["recebedor"]
            atual = parte("pagador")
            continue
        if _OUTRA_SECAO.match(chata):
            atual, fila = None, []
            continue

        if m := _NOME.match(chata):
            if m["papel"]:
                viu_secao, fila = True, []
                atual = parte("pagador" if m["papel"] in ("pagador", "remetente") else "recebedor")
            elif atual is None and not viu_secao:
                atual = parte(None)
            nome = _parece_nome(linha[m.start("nome"):])
            if nome and atual and not atual["rotulado"]:
                atual.update(nome=nome, rotulado=True)
            elif not m["nome"]:
                rotulo = "nome"
            continue

        if m := _PAPEL.match(chata):
            viu_secao, fila = True, []
            atual = parte("pagador" if m["pagador"] else "recebedor")
            if m["nome"] and not atual["nome"]:
                atual["nome"] = _parece_nome(linha[m.start("nome"):])
            # "Pagador: FULANO - CPF ***.879.820-**": o CPF ainda pode estar aqui
            if not re.search(r"\d", linha):
                continue

        rotulado = "cpf" in chata or pendente == "doc"
        cpf = _achar_cpf(linha, rotulado)
        cnpj = not cpf and bool(_CNPJ.search(linha)) and bool(re.search(r"\d", linha))
        if cpf or cnpj:
            if atual is None and not viu_secao:
                atual = parte(None)
                atual["nome"] = _parece_nome(anterior)
            if atual and not atual["cpf"] and not atual["cnpj"]:
                atual.update(cpf=cpf, cnpj=cnpj)
            if fila:
                atual = parte(fila.pop(0))
            elif not viu_secao:
                atual = None
        elif re.fullmatch(r"(?:cpf|cnpj)(?:\s*(?:/|ou)\s*(?:cpf|cnpj))?\s*:?", chata):
            rotulo = "doc"
        elif atual and (nome := _parece_nome(linha)):
            if pendente == "nome" and not atual["rotulado"]:
                atual.update(nome=nome, rotulado=True)
            elif not atual["nome"]:
                atual["nome"] = nome
        anterior = linha

    # Chave Pix que é o próprio CPF já entrega o número inteiro
    for p in partes:
        if p["cpf"] and "*" in p["cpf"]:
            p["cpf"] = next((c for c in chaves if _compativel(p["cpf"], c)), p["cpf"])
        elif p["papel"] == "recebedor" and not p["cpf"] and not p["cnpj"] and len(set(chaves)) == 1:
            if chaves[0] not in {q["cpf"] for q in partes}:
                p["cpf"] = chaves[0]

    return [{k: p[k] for k in ("papel", "nome", "cpf")} for p in partes if p["cpf"] or (p["papel"] and p["nome"])]


# ── Leitura: bytes → linhas de texto ────────────────────────────────────────

_motor = None
# Um OCR por vez: cada leitura já usa todos os núcleos, e em paralelo elas só
# disputariam CPU com as consultas em andamento
_trava = threading.Lock()


def ocr_disponivel() -> bool:
    from importlib.util import find_spec
    return find_spec("rapidocr") is not None


def _ocr(img) -> list[str]:
    """Texto da imagem, com as caixas da mesma altura numa linha só, separadas por tab."""
    global _motor
    if not ocr_disponivel():
        raise OcrIndisponivel("Leitura de imagem indisponível. Envie em PDF.")
    with _trava:
        if _motor is None:
            from rapidocr import RapidOCR
            _motor = RapidOCR(params={"Global.log_level": "warning"})
        r = _motor(img)
    if r.boxes is None:
        return []

    caixas = []
    for caixa, txt in zip(r.boxes, r.txts):
        ys = [float(p[1]) for p in caixa]
        caixas.append(((min(ys) + max(ys)) / 2, max(ys) - min(ys), float(caixa[0][0]), txt))
    caixas.sort()
    linhas: list[list[tuple]] = []
    for c in caixas:
        if linhas and c[0] - linhas[-1][0][0] < min(c[1], linhas[-1][0][1]) / 2:
            linhas[-1].append(c)
        else:
            linhas.append([c])
    return ["\t".join(c[3] for c in sorted(ln, key=lambda c: c[2])) for ln in linhas]


def _preparar(img):
    from PIL import ImageOps
    if img.width * img.height > MAX_PIXELS:
        raise ComprovanteErro("Imagem acima do tamanho permitido.")
    return ImageOps.exif_transpose(img).convert("RGB")


def _ler_imagem(dados: bytes) -> list[str]:
    from PIL import Image
    try:
        img = _preparar(Image.open(io.BytesIO(dados), formats=("JPEG", "PNG", "WEBP")))
    except ComprovanteErro:
        raise
    except Exception as e:
        raise ComprovanteErro("Imagem inválida ou corrompida.") from e
    return _ocr(img)


def _ler_pdf(dados: bytes) -> tuple[list[str], str]:
    from pypdf import PdfReader
    try:
        leitor = PdfReader(io.BytesIO(dados))
        if leitor.is_encrypted and not leitor.decrypt(""):
            raise ComprovanteErro("PDF protegido por senha.")
        paginas = leitor.pages[:MAX_PAGINAS]
        linhas = [ln for p in paginas for ln in (p.extract_text() or "").splitlines()]
        if any(p["cpf"] for p in extrair_partes(linhas)):
            return linhas, "pdf"
        # Sem CPF no texto: ou é escaneado, com a página inteira numa imagem, ou
        # não tem mesmo. A maior imagem da página decide
        imagens = [max((i.image for i in p.images if i.image), key=lambda i: i.width * i.height, default=None)
                   for p in paginas]
        imagens = [_preparar(i) for i in imagens if i and i.width >= 300 and i.height >= 300]
    except ComprovanteErro:
        raise
    except Exception as e:
        raise ComprovanteErro("PDF inválido ou corrompido.") from e
    if not imagens or (linhas and not ocr_disponivel()):
        return linhas, "pdf"
    return linhas + [ln for i in imagens for ln in _ocr(i)], "pdf-ocr"


def ler_comprovante(dados: bytes) -> dict:
    """Lê PDF, JPEG, PNG ou WebP. Levanta ComprovanteErro com a mensagem para o usuário."""
    t0 = time.monotonic()
    # Pelo conteúdo, não pela extensão nem pelo Content-Type, que vêm do cliente
    if dados.startswith(b"%PDF-"):
        linhas, leitura = _ler_pdf(dados)
    elif dados.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n")) or (dados[:4] == b"RIFF" and dados[8:12] == b"WEBP"):
        linhas, leitura = _ler_imagem(dados), "ocr"
    else:
        raise FormatoNaoSuportado("Formatos aceitos: PDF, JPG, PNG e WebP.")
    partes = extrair_partes(linhas)
    log.info("comprovante lido | leitura=%s kb=%d partes=%d com_cpf=%d duracao=%.1fs", leitura,
             len(dados) // 1024, len(partes), sum(bool(p["cpf"]) for p in partes), time.monotonic() - t0)
    if not partes:
        raise ComprovanteErro("Nome e CPF não encontrados no arquivo.")
    return {"leitura": leitura, "partes": partes}
