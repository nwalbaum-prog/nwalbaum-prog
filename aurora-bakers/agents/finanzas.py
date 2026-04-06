"""
agents/finanzas.py — Agente de finanzas: reportes, gastos, análisis financiero
"""
from __future__ import annotations
import logging
from datetime import datetime, timedelta
import anthropic
from tools.sheets import get_records_cached, append_row
from memoria.episodica import guardar_episodio, get_contexto_memoria
import config

logger = logging.getLogger(__name__)


def generar_reporte_financiero() -> str:
    """
    Agrega GASTOS + PEDIDOS + PEDIDOS_MAYORISTAS y retorna un reporte en texto.
    """
    try:
        gastos     = get_records_cached(config.SHEET_GASTOS)
        pedidos    = get_records_cached(config.SHEET_PEDIDOS)
        mayoristas = get_records_cached(config.SHEET_PEDIDOS_MAYORISTAS)
        ingresos   = get_records_cached(config.SHEET_INGRESOS)

        hoy = datetime.now()
        inicio_mes = hoy.replace(day=1)

        def es_este_mes(fecha_str: str) -> bool:
            try:
                for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d', '%d/%m/%Y'):
                    try:
                        fecha = datetime.strptime(str(fecha_str).strip(), fmt)
                        return fecha >= inicio_mes
                    except ValueError:
                        continue
            except Exception:
                pass
            return False

        # Ingresos del mes
        ingresos_mes = sum(
            float(str(r.get('Monto', 0)).replace('$', '').replace('.', '').replace(',', '.') or 0)
            for r in ingresos if es_este_mes(r.get('Fecha', ''))
        )

        # Gastos del mes
        gastos_mes = sum(
            float(str(r.get('Monto', 0)).replace('$', '').replace('.', '').replace(',', '.') or 0)
            for r in gastos if es_este_mes(r.get('Fecha', ''))
        )

        # Pedidos del mes
        pedidos_mes       = [p for p in pedidos    if es_este_mes(p.get('Fecha', ''))]
        mayoristas_mes    = [p for p in mayoristas if es_este_mes(p.get('Fecha', ''))]
        total_pedidos     = len(pedidos_mes)
        total_mayoristas  = len(mayoristas_mes)

        margen = ingresos_mes - gastos_mes
        margen_pct = (margen / ingresos_mes * 100) if ingresos_mes > 0 else 0

        reporte = (
            f"📊 *Reporte Financiero — {hoy.strftime('%B %Y')}*\n\n"
            f"💰 Ingresos: ${ingresos_mes:,.0f}\n"
            f"💸 Gastos:   ${gastos_mes:,.0f}\n"
            f"📈 Margen:   ${margen:,.0f} ({margen_pct:.1f}%)\n\n"
            f"📦 Pedidos minoristas: {total_pedidos}\n"
            f"🏢 Pedidos mayoristas: {total_mayoristas}\n\n"
            f"Consulta detallada en Google Sheets."
        )
        return reporte

    except Exception as e:
        logger.error(f"[finanzas] Error generando reporte: {e}")
        return f"❌ Error generando reporte financiero: {e}"


def registrar_gasto(
    descripcion: str,
    monto: float,
    categoria: str = 'General',
    fecha: str | None = None,
) -> bool:
    """Registra un gasto en la hoja GASTOS."""
    if fecha is None:
        fecha = datetime.now().strftime('%Y-%m-%d')
    try:
        append_row(config.SHEET_GASTOS, [fecha, descripcion, categoria, monto])
        logger.info(f"[finanzas] Gasto registrado: {descripcion} ${monto}")
        return True
    except Exception as e:
        logger.error(f"[finanzas] Error registrando gasto: {e}")
        return False


def ask_finanzas(user_id: str, mensaje: str) -> str:
    """
    Responde consultas financieras usando Claude + datos de Sheets.
    """
    try:
        reporte  = generar_reporte_financiero()
        memoria  = get_contexto_memoria('finanzas', limit=2)
        contexto = f"{reporte}\n\n{memoria}" if memoria else reporte

        cliente = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        resp = cliente.messages.create(
            model=config.MODEL,
            max_tokens=600,
            system=(
                "Eres el agente de finanzas de Aurora Bakers (panadería artesanal en Santiago). "
                "Analiza los datos financieros y responde con claridad y brevedad. "
                "Usa formato WhatsApp (negrita con *, no markdown complejo). "
                "Si ves oportunidades de mejora o alertas, menciónalas proactivamente."
            ),
            messages=[
                {"role": "user", "content": f"Datos actuales:\n{contexto}\n\nConsulta: {mensaje}"},
            ],
        )
        respuesta = resp.content[0].text

        guardar_episodio(
            agente='finanzas',
            pregunta=mensaje,
            respuesta_resumen=respuesta[:300],
            resultado='ok',
        )
        return respuesta

    except Exception as e:
        logger.error(f"[finanzas] Error en ask_finanzas: {e}")
        return f"❌ Error procesando consulta financiera: {e}"
