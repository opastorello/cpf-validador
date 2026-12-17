from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app import config as _cfg
from app import metrics as _m
from app.rate_limit import limiter
from app.services.comprovante import ComprovanteErro, FormatoNaoSuportado, OcrIndisponivel, ler_comprovante

router = APIRouter()

_EXAMPLE = {
    "leitura": "pdf",
    "partes": [
        {"papel": "recebedor", "nome": "EMPRESA EXEMPLO LTDA", "cpf": None},
        {"papel": "pagador", "nome": "FULANO DE TAL", "cpf": "***.879.820-**"},
    ],
}
_BINARIO = {"schema": {"type": "string", "format": "binary"}}


@router.post(
    "/ler",
    summary="Lê nome e CPF de um comprovante de Pix",
    description=(
        "Recebe o arquivo no **corpo da requisição** (PDF, JPG, PNG ou WebP) e devolve quem pagou e quem "
        "recebeu, com o CPF como está no comprovante — normalmente mascarado. Não consulta nenhuma fonte. "
        "O arquivo é processado em memória e descartado. `leitura` é `pdf`, `ocr` ou `pdf-ocr`; no OCR, "
        "confira os dígitos antes de usar. Em produção exige `API_TOKEN` configurado."
    ),
    responses={200: {"content": {"application/json": {"example": _EXAMPLE}}}},
    openapi_extra={"requestBody": {"required": True, "content": {
        t: _BINARIO for t in ("application/pdf", "image/jpeg", "image/png", "image/webp")}}},
)
@limiter.limit(_cfg.RATE_LIMIT_COMPROVANTE)
async def ler(request: Request):
    if not _cfg.COMPROVANTE_LIBERADO:
        raise HTTPException(status_code=403, detail="Leitura de comprovante exige API_TOKEN configurado no servidor.")

    # Corpo bruto em vez de multipart: o parser de multipart grava em disco o que
    # passa de 1 MB, e um comprovante não pode ficar em arquivo temporário
    dados = bytearray()
    async for pedaco in request.stream():
        dados += pedaco
        if len(dados) > _cfg.MAX_COMPROVANTE_MB * 1024 * 1024:
            _m.comprovante_total.labels(result="error").inc()
            raise HTTPException(status_code=413, detail=f"Arquivo acima de {_cfg.MAX_COMPROVANTE_MB} MB.")

    try:
        r = await run_in_threadpool(ler_comprovante, bytes(dados))
    except ComprovanteErro as e:
        _m.comprovante_total.labels(result="error").inc()
        status = 415 if isinstance(e, FormatoNaoSuportado) else 501 if isinstance(e, OcrIndisponivel) else 422
        raise HTTPException(status_code=status, detail=str(e)) from e
    _m.comprovante_total.labels(result=r["leitura"]).inc()
    return r
