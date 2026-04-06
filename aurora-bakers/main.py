"""
main.py — Aurora Bakers Multi-Agent System (refactorizado)

Backward-compatible con todos los endpoints del sistema anterior.
Añade endpoints nuevos: /health, /memoria/*, /autonomo/*, /debug/*
"""
import os
import json
import logging
from datetime import datetime, timedelta
from flask import Flask, request, jsonify, Response

import config
from memoria.contexto import conversaciones
from agents.sophie import ask_sophie
from agents.orquestador import ask_orquestador
from agents.produccion import (
    generar_mensaje_produccion,
    enviar_plan_produccion,
    get_proximos_dias_produccion,
)
from agents.finanzas import generar_reporte_financiero, registrar_gasto
from agents.agenda import get_agenda_resumen, agregar_tarea, agregar_evento
from agents.analista import clientes_inactivos_minoristas, clientes_inactivos_mayoristas
from tools.whatsapp import send_whatsapp_safe
from tools.email_tools import send_email_safe
from tools.sheets import get_records_cached

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
)
logger = logging.getLogger(__name__)

app = Flask(__name__)


# ── Health ────────────────────────────────────────────────────────────────────

@app.route('/health')
def health():
    return jsonify({'status': 'ok', 'ts': datetime.now().isoformat()})


# ── Webhook WhatsApp Meta ─────────────────────────────────────────────────────

@app.route('/webhook/meta', methods=['GET', 'POST'])
def webhook_meta():
    if request.method == 'GET':
        # Verificación del webhook
        mode      = request.args.get('hub.mode')
        token     = request.args.get('hub.verify_token')
        challenge = request.args.get('hub.challenge')
        if mode == 'subscribe' and token == config.META_VERIFY_TOKEN:
            logger.info("[meta] Webhook verificado")
            return Response(challenge, status=200)
        return Response('Forbidden', status=403)

    # POST: mensaje entrante
    try:
        data = request.get_json(silent=True) or {}
        entry = data.get('entry', [{}])[0]
        changes = entry.get('changes', [{}])[0]
        value   = changes.get('value', {})
        messages = value.get('messages', [])

        if not messages:
            return jsonify({'status': 'no_message'}), 200

        msg     = messages[0]
        from_   = msg.get('from', '')
        text    = msg.get('text', {}).get('body', '').strip()

        if not text:
            return jsonify({'status': 'no_text'}), 200

        logger.info(f"[meta] Mensaje de {from_}: {text[:80]}")

        # Enrutar: dueño → orquestador, clientes → sophie
        if from_ == config.OWNER_PHONE:
            respuesta = ask_orquestador(from_, text)
        else:
            respuesta = ask_sophie(from_, text, canal='whatsapp')

        send_whatsapp_safe(from_, respuesta)
        return jsonify({'status': 'ok'}), 200

    except Exception as e:
        logger.error(f"[meta] Error en webhook: {e}")
        return jsonify({'error': str(e)}), 500


# ── Webhook Twilio (llamadas) ─────────────────────────────────────────────────

@app.route('/webhook/call', methods=['POST'])
def webhook_call():
    # Mantener compatibilidad — respuesta TwiML básica
    return Response(
        '<?xml version="1.0"?><Response><Say language="es-MX">Aurora Bakers. Por favor envíanos un mensaje de WhatsApp.</Say></Response>',
        content_type='text/xml',
    )


# ── Producción ────────────────────────────────────────────────────────────────

@app.route('/produccion/preview')
def produccion_preview():
    _check_token()
    fecha = request.args.get('fecha') or (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d')
    mensaje = generar_mensaje_produccion(fecha)
    return jsonify({'fecha': fecha, 'plan': mensaje})


@app.route('/produccion/enviar')
def produccion_enviar():
    _check_token()
    fecha = request.args.get('fecha')
    ok = enviar_plan_produccion(fecha)
    return jsonify({'enviado': ok})


# ── Finanzas ──────────────────────────────────────────────────────────────────

@app.route('/finanzas/reporte')
def finanzas_reporte():
    _check_token()
    reporte = generar_reporte_financiero()
    return jsonify({'reporte': reporte})


@app.route('/finanzas/gasto', methods=['POST'])
def finanzas_gasto():
    _check_token()
    body = request.get_json(silent=True) or {}
    ok = registrar_gasto(
        descripcion=body.get('descripcion', ''),
        monto=float(body.get('monto', 0)),
        categoria=body.get('categoria', 'General'),
        fecha=body.get('fecha'),
    )
    return jsonify({'guardado': ok})


# ── Agenda ────────────────────────────────────────────────────────────────────

@app.route('/agenda/hoy')
def agenda_hoy():
    _check_token()
    resumen = get_agenda_resumen()
    return jsonify({'agenda': resumen})


@app.route('/agenda/enviar-diaria')
def agenda_enviar_diaria():
    _check_token()
    resumen = get_agenda_resumen()
    ok = send_whatsapp_safe(config.OWNER_PHONE, resumen)
    return jsonify({'enviado': ok})


# ── Memoria ───────────────────────────────────────────────────────────────────

@app.route('/memoria/episodios')
def memoria_episodios():
    _check_token()
    from memoria.episodica import get_episodios_agente
    agente = request.args.get('agente', 'sophie')
    limit  = int(request.args.get('limit', 10))
    episodios = get_episodios_agente(agente, limit)
    return jsonify({'agente': agente, 'episodios': episodios})


@app.route('/memoria/conocimiento')
def memoria_conocimiento():
    _check_token()
    from memoria.semantica import get_conocimiento
    categoria = request.args.get('categoria')
    hechos = get_conocimiento(categoria)
    return jsonify({'categoria': categoria, 'hechos': hechos})


@app.route('/memoria/actualizar', methods=['POST'])
def memoria_actualizar():
    _check_token()
    from memoria.semantica import actualizar_conocimiento
    body = request.get_json(silent=True) or {}
    ok = actualizar_conocimiento(
        categoria=body.get('categoria', ''),
        concepto=body.get('concepto', ''),
        valor=body.get('valor', ''),
        fuente=body.get('fuente', 'api'),
        confianza=float(body.get('confianza', 0.8)),
    )
    return jsonify({'guardado': ok})


# ── Autónomo ──────────────────────────────────────────────────────────────────

@app.route('/autonomo/reporte-semanal')
def autonomo_reporte_semanal():
    _check_token()
    reporte = generar_reporte_financiero()
    agenda  = get_agenda_resumen()
    mensaje = f"{reporte}\n\n{agenda}"
    ok_wa   = send_whatsapp_safe(config.OWNER_PHONE, mensaje)
    ok_mail = send_email_safe(config.OWNER_EMAIL, 'Reporte semanal Aurora Bakers', mensaje)
    return jsonify({'whatsapp': ok_wa, 'email': ok_mail})


@app.route('/autonomo/plan-produccion-auto')
def autonomo_plan_produccion():
    _check_token()
    fecha = (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d')
    ok = enviar_plan_produccion(fecha)
    return jsonify({'enviado': ok, 'fecha': fecha})


@app.route('/autonomo/reactivacion-inteligente')
def autonomo_reactivacion():
    _check_token()
    inactivos_min = clientes_inactivos_minoristas(dias=21)
    inactivos_may = clientes_inactivos_mayoristas(dias=14)
    enviados = 0

    for c in inactivos_min[:5]:
        msg = (
            f"Hola {c['nombre'].split()[0]}! 👋 Es Aurora Bakers. "
            f"Hace {c['dias_inactivo']} días que no te vemos. "
            f"¿Te tienta un pan de masa madre esta semana? 🍞"
        )
        if send_whatsapp_safe(c['telefono'], msg):
            enviados += 1

    for c in inactivos_may[:3]:
        msg = (
            f"Hola {c['nombre']}! 👋 Aurora Bakers acá. "
            f"¿Cómo va el stock? Tenemos disponibilidad para esta semana si necesitan. "
            f"¿Coordinamos un pedido?"
        )
        if send_whatsapp_safe(c['telefono'], msg):
            enviados += 1

    return jsonify({
        'minoristas_inactivos': len(inactivos_min),
        'mayoristas_inactivos': len(inactivos_may),
        'mensajes_enviados':    enviados,
    })


@app.route('/autonomo/sincronizar-gastos')
def autonomo_sincronizar_gastos():
    """Placeholder para sincronización de gastos desde fuentes externas."""
    _check_token()
    return jsonify({'status': 'ok', 'message': 'Sin fuentes externas configuradas aún'})


# ── Debug ─────────────────────────────────────────────────────────────────────

@app.route('/debug/ultima-conversacion')
def debug_ultima_conversacion():
    _check_token()
    user_id = request.args.get('user_id', '')
    estado  = conversaciones.get(user_id)
    if not estado:
        return jsonify({'error': 'user_id no encontrado'}), 404
    return jsonify({
        'user_id':         user_id,
        'tipo':            estado.tipo,
        'pedido_guardado': estado.pedido_guardado,
        'num_mensajes':    len(estado.mensajes),
        'ultimos_3':       estado.mensajes[-3:],
    })


@app.route('/debug/contexto-agente')
def debug_contexto_agente():
    _check_token()
    from memoria.episodica import get_contexto_memoria
    agente  = request.args.get('agente', 'sophie')
    contexto = get_contexto_memoria(agente)
    return jsonify({'agente': agente, 'contexto': contexto})


# ── Cron ──────────────────────────────────────────────────────────────────────

@app.route('/cron/reactivacion')
def cron_reactivacion():
    _check_token()
    # Reusar endpoint autónomo
    return autonomo_reactivacion()


@app.route('/preview/reactivacion')
def preview_reactivacion():
    _check_token()
    inactivos_min = clientes_inactivos_minoristas(dias=21)
    inactivos_may = clientes_inactivos_mayoristas(dias=14)
    return jsonify({
        'minoristas': inactivos_min[:10],
        'mayoristas': inactivos_may[:10],
    })


# ── Test ──────────────────────────────────────────────────────────────────────

@app.route('/test')
def test():
    return jsonify({'status': 'ok', 'agente': 'sophie', 'ts': datetime.now().isoformat()})


@app.route('/test-mayorista')
def test_mayorista():
    respuesta = ask_sophie('test_mayorista', 'Hola, somos Café El Origen, RUT 76.123.456-7. Queremos hacer un pedido mayorista.')
    return jsonify({'respuesta': respuesta})


@app.route('/test-orquestador')
def test_orquestador():
    respuesta = ask_orquestador(config.OWNER_PHONE, '¿Cómo va el negocio esta semana?')
    return jsonify({'respuesta': respuesta})


@app.route('/test-sheets')
def test_sheets():
    try:
        from tools.sheets import get_sheet_client
        sp = get_sheet_client()
        hojas = [w.title for w in sp.worksheets()]
        return jsonify({'status': 'ok', 'hojas': hojas})
    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)}), 500


@app.route('/test-dias')
def test_dias():
    return jsonify({'dias_despacho': config.DIAS_DESPACHO})


@app.route('/catalogo')
def catalogo():
    from tools.jumpseller import get_catalogo_texto
    return jsonify({'catalogo': get_catalogo_texto()})


@app.route('/aprendizaje/procesar')
def aprendizaje_procesar():
    """Trigger manual para procesar y guardar aprendizajes del día."""
    _check_token()
    # Placeholder para fase 3: procesamiento nocturno de conversaciones
    return jsonify({'status': 'ok', 'message': 'Aprendizaje automático en Fase 3'})


# ── Helper ────────────────────────────────────────────────────────────────────

def _check_token():
    """Valida el token de cron/admin en query params."""
    token = request.args.get('token', '')
    if token and token != config.CRON_SECRET:
        from flask import abort
        abort(403)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
