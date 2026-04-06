"""
agents/crm.py — CRM: gestión de pipeline, contacto, seguimiento y reportes

Flujo principal:
  1. get_pipeline() → todos los leads agrupados por estado
  2. contactar_lead(id, canal) → Claude genera mensaje personalizado → envía → registra
  3. mover_lead(id, nuevo_estado) → avanza/retrocede en el pipeline
  4. get_leads_para_seguimiento() → leads que necesitan follow-up hoy
  5. generar_reporte_semanal() → métricas de la semana + análisis Claude
"""
from __future__ import annotations
import json
import logging
import hashlib
from datetime import datetime, timedelta
from collections import defaultdict
import anthropic
from tools.sheets import (
    get_records_cached, append_row, find_row,
    get_sheet_client, invalidar_cache, get_or_create_worksheet,
)
from tools.whatsapp import send_whatsapp_safe
from tools.email_tools import send_email_safe
from memoria.episodica import guardar_episodio
import config

logger = logging.getLogger(__name__)

HEADERS_INTERACCIONES = [
    'ID_Interaccion', 'ID_Lead', 'Fecha', 'Canal',
    'Tipo_Mensaje', 'Contenido_Resumen', 'Resultado', 'Agente',
]
HEADERS_LEADS = [
    'ID', 'Nombre', 'Tipo', 'Telefono', 'Email', 'Web',
    'Direccion', 'Comuna', 'Contacto', 'Estado', 'Fuente',
    'Puntuacion', 'Fecha_Descubierto', 'Ultima_Actividad', 'Notas',
]


def _asegurar_hojas() -> None:
    get_or_create_worksheet(config.SHEET_LEADS, HEADERS_LEADS)
    get_or_create_worksheet(config.SHEET_LEAD_INTERACCIONES, HEADERS_INTERACCIONES)


def _iid() -> str:
    import time, random
    return 'I' + hashlib.md5(f"{time.time()}{random.random()}".encode()).hexdigest()[:9].upper()


# ── Pipeline ──────────────────────────────────────────────────────────────────

def get_pipeline() -> dict[str, list[dict]]:
    """Retorna todos los leads agrupados por estado."""
    _asegurar_hojas()
    leads  = get_records_cached(config.SHEET_LEADS)
    grupos = {estado: [] for estado in config.PIPELINE_ESTADOS}
    for lead in leads:
        estado = lead.get('Estado', 'DESCUBIERTO')
        if estado in grupos:
            grupos[estado].append(lead)
    return grupos


def get_metricas_crm() -> dict:
    """Métricas globales del CRM para el dashboard."""
    _asegurar_hojas()
    leads         = get_records_cached(config.SHEET_LEADS)
    interacciones = get_records_cached(config.SHEET_LEAD_INTERACCIONES)

    total = len(leads)
    por_estado = defaultdict(int)
    for l in leads:
        por_estado[l.get('Estado', 'DESCUBIERTO')] += 1

    # Tasa de conversión
    contactados = sum(
        por_estado[e] for e in ['CONTACTADO', 'RESPONDIO', 'INTERESADO', 'PROPUESTA', 'CLIENTE']
    )
    clientes  = por_estado.get('CLIENTE', 0)
    conv_rate = round(clientes / contactados * 100, 1) if contactados > 0 else 0

    # Actividad esta semana
    semana_atras = datetime.now() - timedelta(days=7)
    nuevos_semana = sum(
        1 for l in leads
        if _parse_fecha(l.get('Fecha_Descubierto', '')) and
           _parse_fecha(l.get('Fecha_Descubierto', '')) >= semana_atras
    )
    interacciones_semana = sum(
        1 for i in interacciones
        if _parse_fecha(i.get('Fecha', '')) and
           _parse_fecha(i.get('Fecha', '')) >= semana_atras
    )

    followup_hoy = len(get_leads_para_seguimiento())

    return {
        'total':                  total,
        'por_estado':             dict(por_estado),
        'tasa_conversion':        conv_rate,
        'nuevos_esta_semana':     nuevos_semana,
        'interacciones_semana':   interacciones_semana,
        'followup_hoy':           followup_hoy,
        'clientes_total':         clientes,
    }


# ── Mover lead en pipeline ────────────────────────────────────────────────────

def mover_lead(lead_id: str, nuevo_estado: str, nota: str = '') -> bool:
    """Cambia el estado de un lead en la hoja LEADS."""
    _asegurar_hojas()
    if nuevo_estado not in config.PIPELINE_ESTADOS:
        logger.warning(f"[crm] Estado inválido: {nuevo_estado}")
        return False
    try:
        fila_num = find_row(config.SHEET_LEADS, 'ID', lead_id)
        if not fila_num:
            return False

        sp   = get_sheet_client()
        hoja = sp.worksheet(config.SHEET_LEADS)
        fecha = datetime.now().strftime('%Y-%m-%d %H:%M')

        col_estado   = HEADERS_LEADS.index('Estado') + 1
        col_actividad = HEADERS_LEADS.index('Ultima_Actividad') + 1
        hoja.update_cell(fila_num, col_estado, nuevo_estado)
        hoja.update_cell(fila_num, col_actividad, fecha)
        if nota:
            col_notas = HEADERS_LEADS.index('Notas') + 1
            hoja.update_cell(fila_num, col_notas, nota)

        invalidar_cache(config.SHEET_LEADS)
        _registrar_interaccion(lead_id, 'sistema', 'cambio_estado',
                               f"→ {nuevo_estado}", nota or 'ok')
        logger.info(f"[crm] Lead {lead_id} → {nuevo_estado}")
        return True
    except Exception as e:
        logger.error(f"[crm] Error moviendo lead {lead_id}: {e}")
        return False


# ── Contacto ──────────────────────────────────────────────────────────────────

def contactar_lead(
    lead_id: str,
    canal: str = 'email',
    tipo_mensaje: str = 'primer_contacto',
    mensaje_custom: str = '',
) -> dict:
    """
    Genera mensaje personalizado con Claude, lo envía y registra la interacción.
    canal: 'email' | 'whatsapp'
    tipo_mensaje: 'primer_contacto' | 'seguimiento' | 'propuesta' | 'cierre'
    Retorna: {'enviado': bool, 'mensaje': str, 'canal': str}
    """
    _asegurar_hojas()
    leads = get_records_cached(config.SHEET_LEADS)
    lead  = next((r for r in leads if r.get('ID') == lead_id), None)
    if not lead:
        return {'enviado': False, 'error': 'Lead no encontrado'}

    # Generar mensaje
    mensaje = mensaje_custom or generar_mensaje_prospecting(lead, tipo_mensaje, canal)

    # Enviar
    enviado = False
    destino = ''

    if canal == 'whatsapp' and lead.get('Telefono'):
        destino = lead['Telefono']
        enviado = send_whatsapp_safe(destino, mensaje)
        if not enviado:
            logger.warning(f"[crm] Nota: WhatsApp solo permite mensajes a contactos opt-in. Usar plantillas aprobadas.")

    elif canal == 'email' and lead.get('Email'):
        destino = lead['Email']
        asunto  = _asunto_email(tipo_mensaje, lead.get('Nombre', ''))
        enviado = send_email_safe(destino, asunto, mensaje)

    else:
        logger.warning(f"[crm] Lead {lead_id}: sin {canal} configurado")
        return {'enviado': False, 'error': f'Lead sin {canal}'}

    # Registrar interacción
    resultado = 'enviado' if enviado else 'error_envio'
    _registrar_interaccion(lead_id, canal, tipo_mensaje, mensaje[:300], resultado)

    # Avanzar estado si fue el primer contacto
    if enviado and lead.get('Estado') == 'DESCUBIERTO':
        mover_lead(lead_id, 'CONTACTADO')

    guardar_episodio(
        agente='crm',
        pregunta=f"Contacto {tipo_mensaje} a {lead.get('Nombre')} via {canal}",
        respuesta_resumen=mensaje[:200],
        resultado=resultado,
    )

    return {'enviado': enviado, 'mensaje': mensaje, 'canal': canal, 'destino': destino}


def generar_mensaje_prospecting(
    lead: dict,
    tipo: str = 'primer_contacto',
    canal: str = 'email',
) -> str:
    """Claude genera un mensaje de venta personalizado para el lead."""
    try:
        largo = '150-200 palabras' if canal == 'email' else '3-4 líneas cortas'
        tono  = 'formal pero cálido' if canal == 'email' else 'casual y directo'

        prompts = {
            'primer_contacto': (
                f"Escribe un mensaje de primer contacto de Aurora Bakers para {lead.get('Nombre')} "
                f"({lead.get('Tipo')} en {lead.get('Comuna')}, Santiago).\n"
                f"Aurora Bakers ofrece pan artesanal de masa madre para negocios: restaurantes, cafés, "
                f"hoteles y oficinas. Pan fresco, sin aditivos, entrega semanal.\n"
                f"El mensaje debe ser {tono}, de {largo}, sin sonar spam.\n"
                f"Incluye una llamada a la acción clara (agendar degustación o pedir cotización)."
            ),
            'seguimiento': (
                f"Escribe un follow-up breve para {lead.get('Nombre')} que no respondió el mensaje anterior. "
                f"Tono amigable, sin presión. {largo}. Canal: {canal}."
            ),
            'propuesta': (
                f"Escribe una propuesta de valor para {lead.get('Nombre')} ({lead.get('Tipo')}) "
                f"que mostró interés. Incluye: precios mayoristas (ciabattas $2.400/6u, hogazas desde $6.500), "
                f"condiciones de entrega semanal, mínimo de compra. {largo}."
            ),
            'cierre': (
                f"Escribe un mensaje de cierre para {lead.get('Nombre')} que recibió propuesta. "
                f"Genera urgencia suave (cupos limitados de entrega semanal). {largo}. Canal: {canal}."
            ),
        }

        prompt = prompts.get(tipo, prompts['primer_contacto'])

        cliente = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        resp = cliente.messages.create(
            model=config.MODEL,
            max_tokens=400,
            messages=[{"role": "user", "content": prompt}],
        )
        return resp.content[0].text.strip()

    except Exception as e:
        logger.error(f"[crm] Error generando mensaje: {e}")
        return (
            f"Hola, somos Aurora Bakers — panadería artesanal de masa madre en Santiago. "
            f"Ofrecemos pan fresco para negocios como {lead.get('Nombre')}. "
            f"¿Les interesa una degustación sin compromiso?"
        )


# ── Follow-up ─────────────────────────────────────────────────────────────────

def get_leads_para_seguimiento() -> list[dict]:
    """
    Retorna leads que necesitan follow-up hoy según FOLLOWUP_DIAS.
    Excluye CLIENTE, PERDIDO y DESCUBIERTO.
    """
    _asegurar_hojas()
    leads = get_records_cached(config.SHEET_LEADS)
    hoy   = datetime.now()
    resultado = []

    for lead in leads:
        estado = lead.get('Estado', '')
        dias_espera = config.FOLLOWUP_DIAS.get(estado)
        if not dias_espera:
            continue

        ultima = _parse_fecha(lead.get('Ultima_Actividad', ''))
        if ultima and (hoy - ultima).days >= dias_espera:
            resultado.append(lead)

    resultado.sort(key=lambda x: float(x.get('Puntuacion', 0) or 0), reverse=True)
    return resultado


def ejecutar_seguimientos_automaticos(limit: int = 10) -> dict:
    """
    Envía follow-ups automáticos a los leads que lo requieren.
    Prioriza por puntuación. Limita a `limit` envíos por ejecución.
    """
    leads = get_leads_para_seguimiento()[:limit]
    enviados = 0
    errores  = 0

    for lead in leads:
        canal = 'email' if lead.get('Email') else ('whatsapp' if lead.get('Telefono') else None)
        if not canal:
            continue

        tipo = _tipo_followup(lead.get('Estado', ''))
        result = contactar_lead(lead['ID'], canal, tipo)
        if result.get('enviado'):
            enviados += 1
        else:
            errores += 1

    return {'procesados': len(leads), 'enviados': enviados, 'errores': errores}


def _tipo_followup(estado: str) -> str:
    if estado in ('CONTACTADO',):
        return 'seguimiento'
    if estado in ('INTERESADO',):
        return 'propuesta'
    if estado in ('PROPUESTA',):
        return 'cierre'
    return 'seguimiento'


# ── Reporte semanal ────────────────────────────────────────────────────────────

def generar_reporte_semanal() -> str:
    """
    Genera el reporte semanal de desarrollo de leads con análisis Claude.
    """
    _asegurar_hojas()
    metricas     = get_metricas_crm()
    interacciones = get_records_cached(config.SHEET_LEAD_INTERACCIONES)
    leads        = get_records_cached(config.SHEET_LEADS)

    semana_atras = datetime.now() - timedelta(days=7)
    inter_semana = [
        i for i in interacciones
        if _parse_fecha(i.get('Fecha', '')) and
           _parse_fecha(i.get('Fecha', '')) >= semana_atras
    ]

    # Leads avanzados esta semana
    avanzados = [
        l for l in leads
        if _parse_fecha(l.get('Ultima_Actividad', '')) and
           _parse_fecha(l.get('Ultima_Actividad', '')) >= semana_atras and
           l.get('Estado') not in ('DESCUBIERTO', 'PERDIDO')
    ]

    datos_texto = (
        f"SEMANA: {(datetime.now() - timedelta(days=7)).strftime('%d/%m')} - {datetime.now().strftime('%d/%m/%Y')}\n"
        f"Total leads: {metricas['total']}\n"
        f"Nuevos esta semana: {metricas['nuevos_esta_semana']}\n"
        f"Interacciones: {len(inter_semana)}\n"
        f"Leads avanzados en pipeline: {len(avanzados)}\n"
        f"Clientes totales: {metricas['clientes_total']}\n"
        f"Tasa conversión: {metricas['tasa_conversion']}%\n"
        f"Pipeline: {json.dumps(metricas['por_estado'], ensure_ascii=False)}\n"
        f"Follow-ups pendientes: {metricas['followup_hoy']}"
    )

    try:
        cliente = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        resp = cliente.messages.create(
            model=config.MODEL,
            max_tokens=500,
            messages=[{
                "role": "user",
                "content": (
                    f"Eres el analista de ventas de Aurora Bakers. "
                    f"Genera un reporte semanal de desarrollo de leads en formato WhatsApp "
                    f"(usa *, no markdown complejo). Incluye: resumen ejecutivo, logros, "
                    f"alertas, próximos pasos prioritarios.\n\n"
                    f"Datos:\n{datos_texto}"
                ),
            }],
        )
        analisis = resp.content[0].text.strip()
    except Exception as e:
        logger.error(f"[crm] Error generando análisis del reporte: {e}")
        analisis = datos_texto

    reporte_final = f"📊 *Reporte Semanal CRM — Aurora Bakers*\n\n{analisis}"
    return reporte_final


def enviar_reporte_semanal() -> bool:
    """Genera y envía el reporte semanal por WhatsApp y email."""
    reporte = generar_reporte_semanal()
    ok_wa   = send_whatsapp_safe(config.OWNER_PHONE, reporte)
    ok_mail = send_email_safe(
        config.OWNER_EMAIL,
        f"Reporte Semanal CRM — Aurora Bakers {datetime.now().strftime('%d/%m/%Y')}",
        reporte,
    )
    logger.info(f"[crm] Reporte semanal enviado: WA={ok_wa} mail={ok_mail}")
    return ok_wa or ok_mail


# ── Interacciones ──────────────────────────────────────────────────────────────

def _registrar_interaccion(
    lead_id: str,
    canal: str,
    tipo: str,
    contenido: str,
    resultado: str,
    agente: str = 'crm',
) -> None:
    fecha = datetime.now().strftime('%Y-%m-%d %H:%M')
    fila  = [_iid(), lead_id, fecha, canal, tipo, contenido[:500], resultado, agente]
    try:
        append_row(config.SHEET_LEAD_INTERACCIONES, fila)
    except Exception as e:
        logger.error(f"[crm] Error registrando interacción: {e}")


def get_interacciones_lead(lead_id: str) -> list[dict]:
    """Retorna todas las interacciones de un lead, más reciente primero."""
    _asegurar_hojas()
    todas = get_records_cached(config.SHEET_LEAD_INTERACCIONES)
    filtradas = [i for i in todas if i.get('ID_Lead') == lead_id]
    return sorted(filtradas, key=lambda x: x.get('Fecha', ''), reverse=True)


def registrar_respuesta(
    lead_id: str,
    contenido: str,
    canal: str = 'email',
) -> bool:
    """
    Registra que el lead respondió y avanza el pipeline a RESPONDIO.
    """
    _registrar_interaccion(lead_id, canal, 'respuesta_recibida', contenido, 'respondio')
    leads = get_records_cached(config.SHEET_LEADS)
    lead  = next((r for r in leads if r.get('ID') == lead_id), None)
    if lead and lead.get('Estado') == 'CONTACTADO':
        mover_lead(lead_id, 'RESPONDIO')
    return True


# ── Helpers ────────────────────────────────────────────────────────────────────

def _parse_fecha(fecha_str: str) -> datetime | None:
    for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d', '%d/%m/%Y'):
        try:
            return datetime.strptime(str(fecha_str).strip(), fmt)
        except (ValueError, AttributeError):
            pass
    return None


def _asunto_email(tipo: str, nombre: str) -> str:
    asuntos = {
        'primer_contacto': f'Pan artesanal de masa madre para {nombre} 🍞',
        'seguimiento':     f'Seguimiento — Aurora Bakers para {nombre}',
        'propuesta':       f'Propuesta comercial Aurora Bakers × {nombre}',
        'cierre':          f'Última disponibilidad de entrega semanal — {nombre}',
    }
    return asuntos.get(tipo, f'Aurora Bakers — {nombre}')
