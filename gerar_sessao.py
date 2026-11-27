"""
Rode UMA VEZ para conectar o robô à sua conta do Telegram.
Ele vai pedir: api_id, api_hash, seu telefone (+55...), o código que chegar
no Telegram e, se tiver, a sua senha de verificação em duas etapas.
No final mostra um texto longo (a "sessão"): copie e guarde no GitHub como TG_SESSION.

⚠️ A sessão é a chave da sua conta. NUNCA mande para ninguém (nem para o Claude).
"""
from telethon.sync import TelegramClient
from telethon.sessions import StringSession

api_id = int(input("api_id: ").strip())
api_hash = input("api_hash: ").strip()
with TelegramClient(StringSession(), api_id, api_hash) as cli:
    me = cli.get_me()
    print(f"\nConectado como: {me.first_name} (@{me.username})")
    print("\n===== COPIE TUDO DA LINHA ABAIXO E GUARDE COMO TG_SESSION =====\n")
    print(cli.session.save())
    print("\n===============================================================")
