"""
memoria/episodica.py — Memoria episódica: guarda y recupera episodios de la hoja MEMORIA.

Cada episodio = {agente, pregunta, resumen_respuesta, resultado, aprendizaje}.
Claude extrae el aprendizaje automáticamente en cada guardar.
"""
from __future__ import annotations
import logging
from datetime import datetime
import anthropic
from tools.sheets import append_row, get_records_cached
import config

logger = logging.getLogger(__name__)

# Columnas de la hoja MEMORIA
# Fecha | Agente | Pregunta | Respuesta_Resumen | Resultado | Aprendizaje
COLS_MEMORIA = ['Fecha', 'Agente', 'Pregunta', 'Respuesta_Resumen', 'Resultado', 'Aprendizaje']


def guardar_episodio(
    agente: str,
    pregunta: str,
    respuesta_resumen: str,
    resultado: str = 'ok',
    aprendizaje: str = '',
) -> bool:
    """
    Guarda un episodio en la hoja MEMORIA.
    Si `aprendizaje` está vacío, Claude lo extrae automáticamente (llamada rápida de 50 tokens).
    Retorna True si se guardó correctamente.
    """
    if not aprendizaje:
        aprendizaje = _extraer_aprendizaje(agente, pregunta, respuesta_resumen, resultado)

    fecha = datetime.now().strftime('%Y-%m-%d %H:%M')
    fila  = [fecha, agente, pregunta[:500], respuesta_resumen[:1000], resultado, aprendizaje]

    try:
        append_row(config.SHEET_MEMORIA, fila)
        logger.debug(f"[episodica] Episodio guardado: agente={agente}")
        _rotar_si_necesario()
        return True
    except Exception as e:
        logger.error(f"[episodica] Error guardando episodio: {e}")
        return False


def get_episodios_agente(agente: str, limit: int = 3) -> list[dict]:
    """
    Retorna los últimos `limit` episodios del agente indicado.
    Más reciente primero.
    """
    try:
        registros = get_records_cached(config.SHEET_MEMORIA)
        agente_lower = agente.lower()
        filtrados = [
            r for r in registros
            if str(r.get('Agente', '')).lower() == agente_lower
        ]
        return filtrados[-limit:][::-1]  # últimos N, más reciente primero
    except Exception as e:
        logger.error(f"[episodica] Error leyendo episodios de {agente}: {e}")
        return []


def get_contexto_memoria(agente: str, limit: int = 3) -> str:
    """
    Retorna un bloque de texto listo para incluir en un prompt:
    los últimos episodios del agente como contexto.
    """
    episodios = get_episodios_agente(agente, limit)
    if not episodios:
        return ''

    lineas = ['[Memoria episódica relevante:]']
    for ep in episodios:
        lineas.append(
            f"• [{ep.get('Fecha','')}] {ep.get('Pregunta','')[:100]} → "
            f"{ep.get('Aprendizaje', ep.get('Respuesta_Resumen', ''))[:150]}"
        )
    return '\n'.join(lineas)


# ── Extracción automática de aprendizaje ─────────────────────────────────────

def _extraer_aprendizaje(
    agente: str,
    pregunta: str,
    respuesta: str,
    resultado: str,
) -> str:
    """Llama a Claude con 50 tokens para extraer un aprendizaje breve."""
    try:
        cliente = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        msg = cliente.messages.create(
            model=config.MODEL,
            max_tokens=60,
            messages=[{
                "role": "user",
                "content": (
                    f"Agente: {agente}\n"
                    f"Pregunta: {pregunta[:200]}\n"
                    f"Respuesta: {respuesta[:300]}\n"
                    f"Resultado: {resultado}\n\n"
                    "En máximo 15 palabras, ¿qué patrón o aprendizaje concreto emerge de esta interacción?"
                ),
            }],
        )
        return msg.content[0].text.strip()
    except Exception as e:
        logger.warning(f"[episodica] No se pudo extraer aprendizaje: {e}")
        return resultado


# ── Rotación preventiva ───────────────────────────────────────────────────────

def _rotar_si_necesario() -> None:
    """
    Si la hoja MEMORIA supera MEMORIA_ROTAR_DESDE filas,
    elimina las más antiguas hasta dejarla en MEMORIA_ROTAR_DESDE.
    Operación lazy: solo chequea contra caché (sin forzar lectura extra).
    """
    try:
        registros = get_records_cached(config.SHEET_MEMORIA)
        if len(registros) < config.MEMORIA_ROTAR_DESDE:
            return

        from tools.sheets import get_sheet_client
        sp   = get_sheet_client()
        hoja = sp.worksheet(config.SHEET_MEMORIA)
        exceso = len(registros) - config.MEMORIA_ROTAR_DESDE
        # Filas 2..exceso+1 (fila 1 = header)
        requests_body = [{'deleteDimension': {
            'range': {
                'sheetId':    hoja.id,
                'dimension':  'ROWS',
                'startIndex': 1,
                'endIndex':   1 + exceso,
            }
        }}]
        sp.batch_update({'requests': requests_body})
        logger.info(f"[episodica] Rotación: eliminadas {exceso} filas antiguas de MEMORIA")
    except Exception as e:
        logger.warning(f"[episodica] Error en rotación: {e}")
