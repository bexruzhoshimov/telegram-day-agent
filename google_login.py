"""Bir martalik: Google akkauntga ruxsat beradi (YouTube, Calendar, Gmail, Tasks, Drive) va users/<telegram id>/google_token.json
yaratadi. Ishga tushirish: python google_login.py <telegram id>"""
import json
import os
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

BASE = Path(__file__).parent
flow = InstalledAppFlow.from_client_secrets_file(
    str(BASE / "google_client.json"), [
        "https://www.googleapis.com/auth/youtube.readonly",
        "https://www.googleapis.com/auth/calendar.events",       # o'qish + uchrashuv qo'shish
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/tasks",                 # ikki tomonlama sinxron
        "https://www.googleapis.com/auth/drive.metadata.readonly",  # faqat fayl nomlari, ichi emas
        "https://www.googleapis.com/auth/spreadsheets",          # xarajatlar jadvali
    ])
creds = flow.run_local_server(port=0, access_type="offline", prompt="consent",
                              authorization_prompt_message="Brauzerda ruxsat bering: {url}",
                              success_message="Tayyor. Bu oynani yopishingiz mumkin.")
token = BASE / "users" / sys.argv[1] / "google_token.json"
token.parent.mkdir(parents=True, exist_ok=True)
token.write_text(json.dumps({"refresh_token": creds.refresh_token}))
os.chmod(token, 0o600)
print("GOOGLE_OK" if creds.refresh_token else "REFRESH_TOKEN_YOQ")
