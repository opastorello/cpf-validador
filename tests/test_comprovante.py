"""
Leitura de comprovante de Pix. Todos os comprovantes aqui são fictícios: os
layouts imitam os dos bancos, os nomes e CPFs são os de exemplo do projeto.
"""
import io
import logging

import pytest
from fastapi.testclient import TestClient

from app import config as _cfg
from app.services import comprovante as c

CPF = "151.879.820-95"
MASCARA = "***.879.820-**"
FULANO = "FULANO DE TAL"


def _partes(texto: str) -> dict:
    return {p["papel"]: (p["nome"], p["cpf"]) for p in c.extrair_partes(texto.splitlines())}


# ── layouts ────────────────────────────────────────────────────────────────

SECOES_ROTULADAS = """Comprovante de transferência Pix
01/01/2026 - 10:00:00
 Valor: R$\u00a0100,00
Dados de quem recebeu
 Nome: Beltrana de Souza
 CPF/CNPJ: ***.111.222-**
 Instituição: BANCO EXEMPLO - IP
Dados da transação
 Tipo: Pix
 Número de Controle: E00000000202601011000A0000AaA0aa
Dados de quem fez a transação
 Nome: FULANO DE TAL
 CPF: ***.879.820-**
Ouvidoria
0800 000 0000"""

# colunas separadas por tab, como sai do OCR; o banco omite o CPF do destino e
# o rodapé traz o CNPJ dele próprio
COLUNAS = """Comprovante de
transferência
01 JAN 2026 - 10:00:00
Valor\tR$ 100,00
Destino
Nome\tBeltrana de Souza
Instituição\tBANCO EXEMPLO - IP
Agência\t0001
Conta\t1234567-1
Origem
Nome\tFulano de Tal
Conta\t7654321-1
CPF\t….879.820-
Banco Exemplo S.A. - Instituição de
Pagamento
CNPJ 12.345.678/0001-90"""

LISTA = """Comprovante de Pix
01/janeiro/2026 às 10:00:00.
R$ 100
Origem e destino
Fulano de Tal
Banco Exemplo
CPF: ***.879.820-**
EMPRESAEXEMPLO
contato@exemplo.com.br
CNPJ: 12.345.678/0001-90
N.° da transação
100000000000"""

DE_PARA = """Pix enviado
Para
BELTRANA DE SOUZA
CPF
***.111.222-**
De
FULANO DE TAL
CPF
***.879.820-**"""


def test_secoes_com_rotulo():
    assert _partes(SECOES_ROTULADAS) == {
        "recebedor": ("Beltrana de Souza", "***.111.222-**"), "pagador": (FULANO, MASCARA)}


def test_colunas_com_destino_sem_cpf():
    assert _partes(COLUNAS) == {
        "recebedor": ("Beltrana de Souza", None), "pagador": ("Fulano de Tal", MASCARA)}


def test_lista_origem_e_destino_com_empresa():
    assert _partes(LISTA) == {
        "pagador": ("Fulano de Tal", MASCARA), "recebedor": ("EMPRESAEXEMPLO", None)}


def test_de_para_com_valor_na_linha_de_baixo():
    assert _partes(DE_PARA) == {
        "recebedor": ("BELTRANA DE SOUZA", "***.111.222-**"), "pagador": (FULANO, MASCARA)}


def test_papel_e_nome_na_mesma_linha():
    assert _partes("Pagador: FULANO DE TAL\nCPF: ***.879.820-**") == {"pagador": (FULANO, MASCARA)}
    assert _partes("Nome do pagador: FULANO DE TAL\nCPF do pagador: ***.879.820-**") == {"pagador": (FULANO, MASCARA)}


def test_sem_secao_usa_o_nome_ao_lado_do_cpf():
    assert _partes("Nome: FULANO DE TAL\nCPF: ***.879.820-**") == {None: (FULANO, MASCARA)}


def test_chave_pix_que_e_o_cpf_completa_a_mascara():
    texto = "Dados de quem recebeu\nNome: FULANO DE TAL\nCPF: ***.879.820-**\nChave Pix: 151.879.820-95"
    assert _partes(texto) == {"recebedor": (FULANO, CPF)}
    # chave de outra pessoa não serve, e telefone não é CPF
    assert _partes(texto.replace("151.879.820-95", "151.879.821-76")) == {"recebedor": (FULANO, MASCARA)}
    assert _partes(texto.replace("151.879.820-95", "54999990000")) == {"recebedor": (FULANO, MASCARA)}


def test_chave_pix_vale_para_recebedor_sem_cpf():
    assert _partes("Destino\nNome: FULANO DE TAL\nChave Pix\n15187982095") == {"recebedor": (FULANO, CPF)}


# ── o que o OCR devolve no lugar da máscara ────────────────────────────────

@pytest.mark.parametrize("lido", [
    "CPF: ***.879.820-**", "CPF:***.879.820-**", "CPF\t….879.820-", "CPF\t•••.879.820-••",
    "CPF +**.879.820-**", "CPF: ***,879.820-**", "CPF: XXX.879.820-XX", "CPF: ***.879.820 - **",
])
def test_mascara_lida_com_ruido(lido):
    assert _partes(f"Origem\nNome: FULANO DE TAL\n{lido}") == {"pagador": (FULANO, MASCARA)}


@pytest.mark.parametrize("linha", [
    "R$ 879.820 - 10", "CNPJ: 12.879.820/0001-95", "01/01/2026 - 10:00:00", "0800 879 820",
    "CNPJ: **.879.820/0001-**", "CPF: xxx.xxx.xxx-xx",
])
def test_o_que_nao_e_cpf(linha):
    assert _partes(f"Origem\nNome: FULANO DE TAL\n{linha}") == {"pagador": (FULANO, None)}


# ── arquivo ────────────────────────────────────────────────────────────────

def _pdf(linhas: list[str]) -> bytes:
    """PDF mínimo com texto, montado à mão para não trazer dependência só de teste."""
    texto = "BT /F1 12 Tf 14 TL 40 780 Td " + " ".join(f"({ln}) Tj T*" for ln in linhas) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(texto)} >>\nstream\n{texto}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, pos = "%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        pos.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n" + "".join(f"{p:010d} 00000 n \n" for p in pos)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF"
    return out.encode("latin-1")


def _imagem(formato: str = "PNG", comprovante: bool = True):
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (700, 420), "white")
    if comprovante:
        d, fonte = ImageDraw.Draw(img), ImageFont.load_default(size=30)
        for i, (a, b) in enumerate([("Origem", ""), ("Nome", FULANO), ("Conta", "7654321-1"), ("CPF", MASCARA)]):
            d.text((30, 40 + i * 80), a, "black", fonte)
            d.text((300, 40 + i * 80), b, "black", fonte)
    buf = io.BytesIO()
    img.save(buf, formato)
    return buf.getvalue()


PDF = _pdf(["Origem", "Nome: FULANO DE TAL", "CPF: ***.879.820-**"])
ESPERADO = [{"papel": "pagador", "nome": FULANO, "cpf": MASCARA}]


def test_pdf_com_texto_nao_usa_ocr(monkeypatch):
    monkeypatch.setattr(c, "_ocr", lambda img: pytest.fail("não devia chamar o OCR"))
    assert c.ler_comprovante(PDF) == {"leitura": "pdf", "partes": ESPERADO}


@pytest.mark.parametrize("formato, leitura", [("PNG", "ocr"), ("JPEG", "ocr"), ("WEBP", "ocr"), ("PDF", "pdf-ocr")])
def test_ocr_de_verdade(formato, leitura):
    """Desenha um comprovante e lê com o modelo real, inclusive dentro de PDF escaneado."""
    pytest.importorskip("rapidocr")
    assert c.ler_comprovante(_imagem(formato)) == {"leitura": leitura, "partes": ESPERADO}


def test_sem_ocr_instalado_avisa(monkeypatch):
    monkeypatch.setattr(c, "ocr_disponivel", lambda: False)
    with pytest.raises(c.OcrIndisponivel, match="Envie em PDF"):
        c.ler_comprovante(_imagem())
    assert c.ler_comprovante(PDF)["partes"] == ESPERADO


def test_imagem_gigante_e_recusada_antes_de_decodificar(monkeypatch):
    monkeypatch.setattr(c, "MAX_PIXELS", 1000)
    with pytest.raises(c.ComprovanteErro, match="acima do tamanho"):
        c.ler_comprovante(_imagem())


def test_log_nao_mostra_o_conteudo(caplog):
    with caplog.at_level(logging.DEBUG, logger="comprovante"):
        c.ler_comprovante(PDF)
    assert "partes=1" in caplog.text
    assert "FULANO" not in caplog.text and "879" not in caplog.text


# ── rota ───────────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    import app.auth as _auth
    from app.main import app
    from app.rate_limit import limiter
    monkeypatch.setattr(_auth, "_TOKEN", "")
    monkeypatch.setattr(_cfg, "COMPROVANTE_LIBERADO", True)
    limiter.reset()
    return TestClient(app)


def test_rota_le_o_corpo_da_requisicao(client):
    r = client.post("/comprovante/ler", content=PDF)
    assert r.status_code == 200 and r.json() == {"leitura": "pdf", "partes": ESPERADO}


@pytest.mark.parametrize("corpo, status", [
    (b"", 415), (b"GIF89a....", 415), (b"%PDF-1.4 quebrado", 422), (b"\x89PNG\r\n\x1a\nquebrado", 422),
    (_pdf(["Lista de compras", "Arroz"]), 422),
])
def test_rota_recusa_com_mensagem(client, corpo, status):
    r = client.post("/comprovante/ler", content=corpo)
    assert r.status_code == status and r.json()["detail"]


def test_rota_limita_o_tamanho(client, monkeypatch):
    monkeypatch.setattr(_cfg, "MAX_COMPROVANTE_MB", 0)
    assert client.post("/comprovante/ler", content=PDF).status_code == 413


def test_producao_sem_token_nao_le_nem_mostra_na_tela(client, monkeypatch):
    assert "const COMPROVANTE   = true;" in client.get("/").text
    monkeypatch.setattr(_cfg, "COMPROVANTE_LIBERADO", False)
    assert client.post("/comprovante/ler", content=PDF).status_code == 403
    assert "const COMPROVANTE   = false;" in client.get("/").text


def test_rota_exige_token_quando_configurado(client, monkeypatch):
    import app.auth as _auth
    monkeypatch.setattr(_auth, "_TOKEN", "segredo")
    assert client.post("/comprovante/ler", content=PDF).status_code == 401
