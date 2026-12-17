"""
Normalização do campo de CPF — o JavaScript de verdade, rodado no node.

A interface são ~1.150 linhas de JS dentro de uma string Python, fora do
alcance do pytest: foi exatamente ali que passou o bug do curinga `*`, que o
CI não pegou. Este teste extrai o handler real da página servida e o executa,
então uma alteração no handler é seguida pelo teste em vez de ficar órfã.
"""
import json
import shutil
import subprocess

import pytest

from app.routers.ui import _HTML

node = pytest.mark.skipif(shutil.which("node") is None, reason="node não disponível")

INICIO = "/* ── CPF mask ── */"
FIM = "/* ── timer ── */"

# Campo falso com cursor de verdade: digitar, apagar e colar mexem no valor onde
# o cursor está e disparam os handlers reais, como o navegador faz. `fim` é o
# cursor no fim do texto.
_CAMPO = """
function novoCampo() {
  const h = {};
  return {
    value: '', selectionStart: 0,
    addEventListener(tipo, fn) { (h[tipo] ||= []).push(fn); },
    setSelectionRange(p) { this.selectionStart = p; },
    dispara(tipo, e) { (h[tipo] || []).forEach(fn => fn.call(this, e)); return e; },
    edita(ini, fim, txt, inputType) {
      this.value = this.value.slice(0, ini) + txt + this.value.slice(fim);
      this.selectionStart = ini + txt.length;
      this.dispara('input', {inputType});
    },
    digita(txt) { for (const c of txt) this.edita(this.selectionStart, this.selectionStart, c, 'insertText'); },
    backspace() { const p = this.selectionStart; if (p) this.edita(p - 1, p, '', 'deleteContentBackward'); },
    delete() { const p = this.selectionStart; this.edita(p, p + 1, '', 'deleteContentForward'); },
    cola(txt) {
      const e = {clipboardData: {getData: () => txt}, barrado: false, preventDefault() { this.barrado = true; }};
      this.dispara('paste', e);
      if (!e.barrado) this.edita(this.selectionStart, this.selectionStart, txt, 'insertFromPaste');
    },
  };
}
const $cpf = novoCampo(), $nome = novoCampo();
"""


def _bloco_da_mascara() -> str:
    ini = _HTML.index(INICIO)
    return _HTML[ini:_HTML.index(FIM, ini)]


def _rodar(casos: list[dict]) -> list[list]:
    """Cada caso: valor inicial, cursor (None = fim) e ações. Devolve [valor, cursor]."""
    script = """
%s
%s
console.log(JSON.stringify(%s.map(({valor, cursor, acoes}) => {
  $cpf.value = valor;
  $cpf.selectionStart = cursor ?? valor.length;
  for (const [acao, ...args] of acoes) $cpf[acao](...args);
  return [$cpf.value, $cpf.selectionStart];
})));
""" % (_CAMPO, _bloco_da_mascara(), json.dumps(casos))
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _rodar_no_node(entradas: list[str]) -> list[str]:
    """Digita cada entrada, caractere a caractere, num campo vazio."""
    casos = [{"valor": "", "cursor": None, "acoes": [["digita", t]]} for t in entradas]
    return [valor for valor, _ in _rodar(casos)]


def _colar(texto: str, valor: str = "", cursor: int | None = None) -> str:
    return _rodar([{"valor": valor, "cursor": cursor, "acoes": [["cola", texto]]}])[0][0]


def test_bloco_da_mascara_existe():
    """Se alguém renomear os marcadores, o teste avisa em vez de silenciar."""
    bloco = _bloco_da_mascara()
    assert "$cpf.addEventListener('input'" in bloco
    assert "$cpf.addEventListener('paste'" in bloco


@node
def test_todos_os_curingas_viram_asterisco():
    entradas = [
        "***879820**", "XXX879820XX", "xxx879820xx",
        "???879820??", "___879820__", "###879820##", "*X?879820_#",
    ]
    saidas = _rodar_no_node(entradas)
    assert saidas == ["***.879.820-**"] * len(entradas), saidas


@node
def test_formata_enquanto_digita():
    assert _rodar_no_node(["151", "151879", "151879820", "15187982095"]) == [
        "151", "151.879", "151.879.820", "151.879.820-95",
    ]


@node
def test_descarta_letras_e_limita_a_11_posicoes():
    assert _rodar_no_node(["AAA879820BB"]) == ["879.820"]
    assert _rodar_no_node(["1518798209599999"]) == ["151.879.820-95"]


@node
def test_separadores_digitados_nao_duplicam():
    assert _rodar_no_node(["151.879.820-95", "151 879 820 95"]) == [
        "151.879.820-95", "151.879.820-95",
    ]


CPF = "151.879.820-95"
OUTRO = "151.979.820-95"


@node
@pytest.mark.parametrize("texto", [
    CPF,
    "15187982095",
    "\u00a0151 879\u00a0820 \u2013 95\n",           # espaço não-quebrável e travessão
    "CPF: 151.879.820-95",
    "FELIX XAVIER 151.879.820-95",                  # o X do nome não é curinga
    "01/02/2020 151.879.820-95",                    # os dígitos da data não entram
    "15187982095\tFULANO DE TAL",                   # linha de planilha
])
def test_colar_acha_o_cpf_no_texto(texto):
    assert _colar(texto) == CPF


@node
@pytest.mark.parametrize("c", list("*Xx?_#•●∙·∗＊×■█"))
def test_colar_mascara_preserva_as_posicoes(c):
    """Símbolo de máscara descartado puxava os dígitos: •••.879.820-•• → 879.820."""
    assert _colar(f"{c * 3}.879.820-{c * 2}") == "***.879.820-**"
    assert _colar(f"{c * 3}879820") == "***.879.820"


@node
@pytest.mark.parametrize("cursor", [None, 0, 5])
def test_colar_cpf_substitui_o_que_estava_no_campo(cursor):
    assert _colar(OUTRO, valor=CPF, cursor=cursor) == OUTRO


@node
def test_colar_trecho_entra_no_cursor():
    assert _colar("879", valor="151.820", cursor=3) == "151.879.820"


@node
def test_digitar_no_meio_do_campo_cheio_troca_so_aquela_posicao():
    """Empurrava o resto: 15*.187.982-09, com o último dígito perdido."""
    assert _rodar([
        {"valor": CPF, "cursor": 2, "acoes": [["digita", "*"]]},
        {"valor": CPF, "cursor": 4, "acoes": [["digita", "**"]]},
        {"valor": CPF, "cursor": None, "acoes": [["digita", "7"]]},
    ]) == [["15*.879.820-95", 3], ["151.**9.820-95", 6], [CPF, 14]]


@node
def test_apagar_atravessa_o_separador():
    """O ponto apagado era reposto e o cursor voltava para depois dele."""
    assert _rodar([
        {"valor": CPF, "cursor": 4, "acoes": [["backspace"], ["backspace"]]},
        {"valor": CPF, "cursor": 3, "acoes": [["delete"], ["delete"]]},
        {"valor": CPF, "cursor": None, "acoes": [["backspace"]] * 11},
    ]) == [["158.798.209-5", 2], ["151.798.209-5", 4], ["", 0]]


# ── rótulos que dependem da fonte ──────────────────────────────────────────

def test_html_injeta_a_capacidade_de_captcha(monkeypatch):
    """A página serve true/false conforme a fonte ativa; os rótulos dos passos
    são escolhidos a partir disso."""
    import asyncio

    import app.routers.ui as ui_mod
    from app.services.sources import get_fonte

    def _com(fonte):
        monkeypatch.setattr(ui_mod, "get_fonte", lambda *a, **k: get_fonte(fonte))
        return asyncio.run(ui_mod.ui())

    html_trt3 = _com("trt3")
    assert "const USA_CAPTCHA   = true;" in html_trt3

    html_exemplo = _com("exemplo")
    assert "const USA_CAPTCHA   = false;" in html_exemplo
    assert "__USA_CAPTCHA__" not in html_exemplo   # placeholder foi substituído


def test_html_mostra_a_fonte_ativa(monkeypatch):
    """Com as mensagens padronizadas, o rótulo da fonte é a única pista de onde
    o resultado veio."""
    import asyncio

    import app.routers.ui as ui_mod
    from app.services.sources import get_fonte

    monkeypatch.setattr(ui_mod, "get_fonte", lambda *a, **k: get_fonte("exemplo"))
    html = asyncio.run(ui_mod.ui())
    assert "Fonte de exemplo" in html
    assert "__FONTE_ROTULO__" not in html


def test_plural_de_variacoes_esta_correto():
    """Concatenar 'variação' + 'ões' dava "variaçãoões" na tela."""
    assert "variaçãoões" not in _HTML
    assert "variaç${totalCandidatos!==1?'ões':'ão'}" in _HTML
