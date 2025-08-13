import asyncio
import time
import random
from collections import defaultdict

from telegram import (
    Update,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# =========================
# CONFIGURACIÓN INICIAL
# =========================
BOT_TOKEN = "7840721635:AAEv0MOOPMqxJh0OC9ZRVCvCrrd_1gskfNI"  # <- PON AQUÍ TU TOKEN
# Si tu bot solo se usa en un grupo, puedes fijarlo:
# GROUP_ID = -1001234567890
# Si no, el bot funcionará en cualquier chat/grupo donde esté.

# Configuración editable (minutos/segundos)
config = {
    "ruleta1_wait_min": 20,    # minutos para la 1ª ruleta
    "ruleta2_wait_min": 20,    # minutos para la 2ª ruleta (foto)
    "inactivity_min": 60,      # minutos para considerar "inactivo"
}

# =========================
# ESTADOS / MEMORIA
# =========================
# Última actividad (por chat y usuario)
last_active: dict[int, dict[int, float]] = defaultdict(dict)

# Usuarios silenciados por chat
muted_users: dict[int, set[int]] = defaultdict(set)

# Sesión de ruleta1 por chat
# { chat_id: {
#     "target_id": int,
#     "first_msg_id": int,
#     "first_time": float,
#     "responded": bool,
#     "second_msg_id": int | None,
#     "second_replied_by_other": bool
#   } }
ruleta1_session: dict[int, dict] = {}

# Sesión de ruleta2 por chat
# { chat_id: {
#     "target_id": int,
#     "start_time": float,
#     "sent_photo": bool
#   } }
ruleta2_session: dict[int, dict] = {}

# Para que /settings sepa a qué chat apuntan los cambios (por admin user_id)
settings_target_chat: dict[int, int] = {}

# =========================
# UTILIDADES
# =========================
async def mention(user) -> str:
    if user.username:
        return f"@{user.username}"
    return f"[{user.first_name}](tg://user?id={user.id})"

async def is_admin(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
        admin_ids = {a.user.id for a in admins}
        return user_id in admin_ids
    except Exception:
        return False

def minutes_to_seconds(m: int) -> int:
    return max(1, int(m)) * 60

def now_ts() -> float:
    return time.time()

async def pick_random_member(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    """
    Selecciona un usuario humano "conocido": unión de admins + usuarios que hayan hablado
    desde que el bot está en el grupo. Excluye bots.
    """
    user_ids: set[int] = set(last_active[chat_id].keys())
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
        for a in admins:
            if not a.user.is_bot:
                user_ids.add(a.user.id)
    except Exception:
        pass

    # Eliminar posibles bots por seguridad (si se coló alguno)
    cleaned = []
    for uid in user_ids:
        try:
            member = await context.bot.get_chat_member(chat_id, uid)
            if not member.user.is_bot:
                cleaned.append(uid)
        except Exception:
            continue

    if not cleaned:
        return None
    return random.choice(cleaned)

# =========================
# COMANDOS BÁSICOS
# =========================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🤖 Bot activo. Usa /saludo, /ruleta1, /ruleta2, /mute (respondiendo), /unmute (respondiendo) y /settings.")

async def saludo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("¡Hola! 👋 Espero que tengas un gran día.")

# =========================
# RULETA 1
# =========================
async def ruleta1(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    # Ahora: cualquiera puede ejecutarla
    target_id = await pick_random_member(chat.id, context)
    if not target_id:
        await update.message.reply_text("No tengo suficientes miembros registrados para la ruleta. Que alguien hable primero 😊")
        return

    # Evitar elegir al propio bot
    try:
        me = await context.bot.get_me()
        if target_id == me.id:
            # intenta otra vez una vez
            target_id = await pick_random_member(chat.id, context)
            if not target_id or target_id == me.id:
                await update.message.reply_text("No pude elegir un integrante válido, intenta de nuevo.")
                return
    except Exception:
        pass

    member = await context.bot.get_chat_member(chat.id, target_id)
    m = await mention(member.user)

    # Enviar primer mensaje
    first = await update.message.reply_text(
        f"{m} Hola!!! Cuéntanos cómo te ha ido",
        parse_mode="Markdown"
    )

    # Guardar sesión
    ruleta1_session[chat.id] = {
        "target_id": target_id,
        "first_msg_id": first.message_id,
        "first_time": now_ts(),
        "responded": False,
        "second_msg_id": None,
        "second_replied_by_other": False,
    }

    wait_seconds = minutes_to_seconds(config["ruleta1_wait_min"])
    context.job_queue.run_once(
        ruleta1_timeout_job,
        when=wait_seconds,
        chat_id=chat.id,
        name=f"r1_{chat.id}",
    )

async def ruleta1_timeout_job(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.chat_id
    sess = ruleta1_session.get(chat_id)
    if not sess:
        return

    # Si el objetivo respondió, no hacemos nada
    if sess.get("responded"):
        return

    # Enviar segundo mensaje (recordatorio)
    try:
        member = await context.bot.get_chat_member(chat_id, sess["target_id"])
        m = await mention(member.user)
        second = await context.bot.send_message(
            chat_id,
            f"{m} No me respondiste mi mensaje  :(",
            parse_mode="Markdown"
        )
        sess["second_msg_id"] = second.message_id
        ruleta1_session[chat_id] = sess
    except Exception as e:
        # Si falla, limpiamos sesión
        ruleta1_session.pop(chat_id, None)

# =========================
# RULETA 2
# =========================
async def ruleta2(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat

    # Ahora: cualquiera puede ejecutarla
    target_id = await pick_random_member(chat.id, context)
    if not target_id:
        await update.message.reply_text("No tengo suficientes miembros registrados para la ruleta. Que alguien hable primero 😊")
        return

    # Evitar elegir al propio bot
    try:
        me = await context.bot.get_me()
        if target_id == me.id:
            target_id = await pick_random_member(chat.id, context)
            if not target_id or target_id == me.id:
                await update.message.reply_text("No pude elegir un integrante válido, intenta de nuevo.")
                return
    except Exception:
        pass

    member = await context.bot.get_chat_member(chat.id, target_id)
    m = await mention(member.user)

    await update.message.reply_text(
        f"{m} Holaa!!! Has entrado al juego de la ruleta, tienes que enviar una foto hot(nude) en menos de {config['ruleta2_wait_min']} minutos y si no lo haces perderás el juego y serás eliminado",
        parse_mode="Markdown"
    )

    ruleta2_session[chat.id] = {
        "target_id": target_id,
        "start_time": now_ts(),
        "sent_photo": False,
    }

    wait_seconds = minutes_to_seconds(config["ruleta2_wait_min"])
    context.job_queue.run_once(
        ruleta2_timeout_job,
        when=wait_seconds,
        chat_id=chat.id,
        name=f"r2_{chat.id}",
    )

async def ruleta2_timeout_job(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.chat_id
    sess = ruleta2_session.get(chat_id)
    if not sess:
        return

    if sess.get("sent_photo"):
        return  # se salvó

    target_id = sess["target_id"]
    try:
        # Expulsar
        await context.bot.ban_chat_member(chat_id, target_id)
        member = await context.bot.get_chat_member(chat_id, target_id)
        m = await mention(member.user)
        await context.bot.send_message(chat_id, f"{m} GAME OVER", parse_mode="Markdown")
    except Exception as e:
        await context.bot.send_message(chat_id, "No pude expulsar al usuario (¿soy admin?).")
    finally:
        ruleta2_session.pop(chat_id, None)

# =========================
# MUTE / UNMUTE (solo admins)
# =========================
async def mute_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    if not await is_admin(chat.id, user.id, context):
        await update.message.reply_text("❌ Solo los administradores pueden usar /mute.")
        return

    if not update.message.reply_to_message:
        await update.message.reply_text("Usa /mute **respondiendo** al mensaje del usuario a silenciar.", parse_mode="Markdown")
        return

    target = update.message.reply_to_message.from_user
    try:
        await context.bot.restrict_chat_member(
            chat.id,
            target.id,
            permissions=ChatPermissions(can_send_messages=False)
        )
        muted_users[chat.id].add(target.id)
        m = await mention(target)
        await update.message.reply_text(f"{m} quedó silenciado.", parse_mode="Markdown")
    except Exception:
        await update.message.reply_text("No pude silenciar (¿tengo permisos de admin?).")

async def unmute_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    if not await is_admin(chat.id, user.id, context):
        await update.message.reply_text("❌ Solo los administradores pueden usar /unmute.")
        return

    if not update.message.reply_to_message:
        await update.message.reply_text("Usa /unmute **respondiendo** al mensaje del usuario a reactivar.", parse_mode="Markdown")
        return

    target = update.message.reply_to_message.from_user
    try:
        await context.bot.restrict_chat_member(
            chat.id,
            target.id,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_media_messages=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True
            )
        )
        muted_users[chat.id].discard(target.id)
        m = await mention(target)
        await update.message.reply_text(f"{m} ya puede hablar.", parse_mode="Markdown")
    except Exception:
        await update.message.reply_text("No pude quitar el silencio (¿tengo permisos de admin?).")

# =========================
# SETTINGS (solo admins, por DM)
# =========================
def settings_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    r1 = config["ruleta1_wait_min"]
    r2 = config["ruleta2_wait_min"]
    ina = config["inactivity_min"]
    kb = [
        [InlineKeyboardButton(f"⏳ Ruleta1: {r1}m (-5)", callback_data=f"cfg:r1:-5:{chat_id}"),
         InlineKeyboardButton("(+5)", callback_data=f"cfg:r1:+5:{chat_id}")],
        [InlineKeyboardButton(f"📸 Ruleta2: {r2}m (-5)", callback_data=f"cfg:r2:-5:{chat_id}"),
         InlineKeyboardButton("(+5)", callback_data=f"cfg:r2:+5:{chat_id}")],
        [InlineKeyboardButton(f"🕒 Inactividad: {ina}m (-10)", callback_data=f"cfg:ina:-10:{chat_id}"),
         InlineKeyboardButton("(+10)", callback_data=f"cfg:ina:+10:{chat_id}")],
        [InlineKeyboardButton("🔇 Ver silenciados", callback_data=f"cfg:show_m:{chat_id}"),
         InlineKeyboardButton("👥 Ver inactivos", callback_data=f"cfg:show_i:{chat_id}")],
        [InlineKeyboardButton("Cerrar", callback_data=f"cfg:close:{chat_id}")]
    ]
    return InlineKeyboardMarkup(kb)

async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    # Debe ejecutarse desde el grupo (para saber qué chat configurar)
    if chat.type in ("group", "supergroup"):
        if not await is_admin(chat.id, user.id, context):
            await update.message.reply_text("❌ Solo admins.")
            return

        settings_target_chat[user.id] = chat.id
        # Intentar DM
        try:
            await context.bot.send_message(
                user.id,
                "⚙️ Configuración del bot",
                reply_markup=settings_keyboard(chat.id)
            )
            await update.message.reply_text("Te envié el menú por privado. Si no te llegó, escríbeme primero por DM.")
        except Exception:
            await update.message.reply_text(
                "No pude enviarte DM. Abre el chat conmigo y usa /settings otra vez."
            )
    else:
        # Si lo escriben en DM, usar último chat recordado
        target = settings_target_chat.get(user.id)
        if not target:
            await update.message.reply_text(
                "Necesito saber qué grupo configurar. Usa /settings desde el grupo."
            )
            return
        await update.message.reply_text(
            "⚙️ Configuración del bot",
            reply_markup=settings_keyboard(target)
        )

async def settings_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        kind, what, delta, chat_id_str = q.data.split(":", 3)
    except ValueError:
        # Acciones con menos campos (como close)
        parts = q.data.split(":")
        if len(parts) >= 3 and parts[1] == "close":
            await q.edit_message_text("Menú cerrado.")
            return
        return

    chat_id = int(chat_id_str)

    if what == "r1":
        change = int(delta)
        config["ruleta1_wait_min"] = max(1, config["ruleta1_wait_min"] + change)
        await q.edit_message_text(
            "⚙️ Configuración actualizada.",
            reply_markup=settings_keyboard(chat_id)
        )

    elif what == "r2":
        change = int(delta)
        config["ruleta2_wait_min"] = max(1, config["ruleta2_wait_min"] + change)
        await q.edit_message_text(
            "⚙️ Configuración actualizada.",
            reply_markup=settings_keyboard(chat_id)
        )

    elif what == "ina":
        change = int(delta)
        config["inactivity_min"] = max(1, config["inactivity_min"] + change)
        await q.edit_message_text(
            "⚙️ Configuración actualizada.",
            reply_markup=settings_keyboard(chat_id)
        )

    elif what == "show_m":
        # Ver silenciados
        ids = list(muted_users.get(chat_id, set()))
        if not ids:
            txt = "No hay usuarios silenciados."
        else:
            lines = []
            for uid in ids:
                try:
                    member = await context.bot.get_chat_member(chat_id, uid)
                    lines.append(f"- {await mention(member.user)}")
                except Exception:
                    lines.append(f"- {uid}")
            txt = "🔇 Silenciados:\n" + "\n".join(lines)
        await q.edit_message_text(
            txt, parse_mode="Markdown",
            reply_markup=settings_keyboard(chat_id)
        )

    elif what == "show_i":
        # Ver inactivos según configuración
        cutoff = now_ts() - minutes_to_seconds(config["inactivity_min"])
        users_map = last_active.get(chat_id, {})
        if not users_map:
            txt = "No tengo actividad registrada aún."
        else:
            inactivos = [uid for uid, ts in users_map.items() if ts < cutoff]
            if not inactivos:
                txt = "No hay usuarios inactivos según el umbral actual."
            else:
                lines = []
                for uid in inactivos:
                    try:
                        member = await context.bot.get_chat_member(chat_id, uid)
                        lines.append(f"- {await mention(member.user)}")
                    except Exception:
                        lines.append(f"- {uid}")
                txt = "👥 Inactivos:\n" + "\n".join(lines)
        await q.edit_message_text(
            txt, parse_mode="Markdown",
            reply_markup=settings_keyboard(chat_id)
        )

# =========================
# MENSAJES (TRACK + REGLAS RULETAS)
# =========================
async def on_any_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return
    chat_id = msg.chat.id
    user = msg.from_user

    # Registrar actividad
    last_active[chat_id][user.id] = now_ts()

    # --- Regla Ruleta1 ---
    sess1 = ruleta1_session.get(chat_id)
    if sess1:
        target_id = sess1["target_id"]
        # Si el objetivo escribió algo antes del timeout, marcar responded
        if user.id == target_id and not sess1["responded"]:
            sess1["responded"] = True
            ruleta1_session[chat_id] = sess1

        # Si alguien responde al segundo mensaje y NO es el objetivo
        if sess1.get("second_msg_id") and not sess1.get("second_replied_by_other"):
            if msg.reply_to_message and msg.reply_to_message.message_id == sess1["second_msg_id"]:
                if user.id != target_id:
                    await msg.reply_text("Me hizo sentir mal que no me respondiera")
                    sess1["second_replied_by_other"] = True
                    ruleta1_session[chat_id] = sess1

    # --- Regla Ruleta2 ---
    sess2 = ruleta2_session.get(chat_id)
    if sess2 and user.id == sess2["target_id"] and not sess2["sent_photo"]:
        # Salvación solo si envía foto
        if msg.photo:
            sess2["sent_photo"] = True
            ruleta2_session[chat_id] = sess2
            await msg.reply_text("¡Te salvaste! 📸👌")

# Para registrar nuevos miembros como "activos" desde su entrada
async def on_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.new_chat_members:
        return
    chat_id = msg.chat.id
    for m in msg.new_chat_members:
        if not m.is_bot:
            last_active[chat_id][m.id] = now_ts()

# =========================
# MAIN
# =========================
def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    # Comandos
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("saludo", saludo))
    app.add_handler(CommandHandler("ruleta1", ruleta1))
    app.add_handler(CommandHandler("ruleta2", ruleta2))
    app.add_handler(CommandHandler("mute", mute_cmd))
    app.add_handler(CommandHandler("unmute", unmute_cmd))
    app.add_handler(CommandHandler("settings", settings_cmd))

    # Callbacks del menú
    app.add_handler(CallbackQueryHandler(settings_cb, pattern=r"^cfg:"))

    # Mensajes
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, on_new_members))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, on_any_message))

    print("🤖 Bot corriendo...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
