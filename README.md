# Day Agent — Telegram kun yordamchisi

Talabalar uchun shaxsiy Telegram bot: vazifalar, eslatmalar, kundalik, dars jadvali, xarajatlar va Telegram
akkauntingizdagi muhim narsalarni kuzatib boradi. Matn yoki ovozli xabar bilan o'zbekcha gaplashadi.
Bir nechta user, admin tasdig'i bilan.

## Nimalar qiladi

- **Vazifa, eslatma, kundalik** — "ertaga 15:00 da Sardorga qo'ng'iroq qilishni eslat", ovozli ham.
- **Dars jadvali** ([ilmvaqti.uz](https://www.ilmvaqti.uz)) — bugungi/ertangi darslar, kechki sarhisob va ertangi reja.
- **Telegram akkaunt** (Telethon, user roziligi bilan, bot ichida kod tugmalar orqali kiriladi):
  HUMO xabarlaridan xarajatlar, o'quv guruhlaridan uy vazifalar, sizga berilgan topshiriqlar, javobsiz qolgan
  xabarlar, user nomidan xabar yuborish.
- **Yozishmalar tahlili** — qaysi soatda faolsiz, kim bilan ko'p yozishasiz (PNG dashboard), yozish uslubingiz:
  bot javoblarini shu uslubda yozadi.
- **Moliya** — HUMO tranzaksiyalari, naqd pul, qarzlar, byudjet, Google Sheets'ga hisobot.
- **Google** — Calendar, Tasks, Gmail, Drive (har user o'z akkauntini ulaydi).
- **Boshqalar** — YouTube tavsiyalar, kino seanslari (afisha.uz), ingliz/rus so'z o'rganish, ob-havo.
- **AI** — Gemini, OpenAI, Claude, Groq: har user o'z kalitlarini qo'shadi, bo'lmasa admin kalitlari kunlik limit bilan.
- **Admin panel** (`/admin`) — userlarni tasdiqlash/bloklash, xatolar (traceback bilan), xabar tarqatish.
- **O'zini tahrirlash** (`/dev <so'rov>`, ixtiyoriy) — admin so'raganda Gemini kod yozadi, alohida userda testdan
  o'tkaziladi, admin diff'ni ko'rib ✅ bosgandan keyin deploy qilinadi (`deploy/`).

## ⚠️ Maxfiylik

Bot userlarning Telegram akkauntiga kiradi va ularning o'z xabarlari matnini serverda saqlaydi (tahlil uchun).
Server egasi bu ma'lumotlarni ko'ra oladi. Sessiyalar va kalitlar `SECRET_KEY` bilan shifrlanadi, lekin kalit ham
shu serverda turadi. Botni boshqalarga ochsangiz, ularni bu haqda ogohlantiring (bot buni `/start` da o'zi
aytadi) va serverni himoyalang.

## O'rnatish

Python 3.12 kerak.

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
```

`.env` fayl yarating:

```
BOT_TOKEN=...          # @BotFather dan
TG_API_ID=...          # https://my.telegram.org -> API development tools
TG_API_HASH=...
ADMIN_IDS=123456789    # sizning Telegram ID'ingiz (vergul bilan bir nechta)
```

`SECRET_KEY` birinchi ishga tushganda o'zi yaratiladi va `.env` ga yoziladi. **Uni saqlab qo'ying**: yo'qolsa,
saqlangan sessiya va kalitlarni ochib bo'lmaydi.

Ishga tushirish:

```bash
venv/bin/python agent.py
```

Keyin botga `/start` bosing va AI kalitini qo'shing: ⚙️ Sozlamalar → 🔑 AI kalitlar (yoki kalitni chatga tashlang).
Bepul Gemini kaliti: https://aistudio.google.com/apikey

Google funksiyalari uchun Google Cloud'da OAuth client (Desktop app) yarating, `google_client.json` qilib shu
papkaga qo'ying va har user uchun: `venv/bin/python google_login.py <telegram id>`.

## Testlar

```bash
BOT_TOKEN=x venv/bin/python -m unittest discover tests
```

## Serverda

Masalan systemd bilan, `/opt/day-agent` da alohida user nomidan (`Restart=always`). `deploy/` dagi fayllar faqat
o'zini tahrirlash funksiyasi uchun kerak: test servisi alohida `dayagent-dev` user nomidan ishlaydi va
`/opt/day-agent` ni ko'rmaydi, deploy servisi yangi kod ishga tushmasa eski commit'ga qaytaradi. Ichidagi
izohlarda qayerga o'rnatish yozilgan.
