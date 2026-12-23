# LINE OA แชทบอทเช็กสต็อกและตัดสต็อกสินค้า (Python + FastAPI + PostgreSQL/Supabase)

แชทบอทสำหรับ LINE Official Account ใช้เช็กสต็อกสินค้า (แสดงรูปสินค้า + ยอดแยก 5 คลัง) และตัดสต็อกผ่าน LINE ได้อย่างปลอดภัย มีระบบล็อกอินผ่านหน้า LIFF

## ฟีเจอร์
- 🔐 ล็อกอินด้วยชื่อผู้ใช้/รหัสผ่านผ่านหน้าเว็บ LIFF (รหัสผ่านไม่ถูกพิมพ์ในห้องแชท) แล้วผูกบัญชี LINE เข้ากับผู้ใช้
- 🔒 เก็บรหัสผ่านแบบ Argon2id, เก็บเฉพาะ SHA-256 ของ session token, ตรวจสอบลายเซ็น X-Line-Signature ทุก webhook
- 🖼️ ตอบผลเช็กสต็อกเป็นการ์ด Flex Message พร้อมรูปสินค้า และยอด **พร้อมขาย / มีจริง / ติดจอง / กำลังเข้า** ของทั้ง 5 คลัง
- ✂️ ตัดสต็อกผ่าน LINE พร้อมการ์ดยืนยัน (ปุ่มยืนยันใช้ token ที่เซ็นด้วย HMAC และมีวันหมดอายุ) ฟังก์ชัน deduct_stock ในฐานข้อมูลทำงานแบบ atomic: ล็อกแถว, ตรวจสิทธิ์, กันยอดติดลบ, กันตัดซ้ำ
- 👥 แยกสิทธิ์ 4 ระดับ: admin, warehouse, sales, viewer และกำหนดสิทธิ์ตัดสต็อกรายคลังได้

## โครงสร้างโปรเจกต์
    line-stock-bot/
    ├── app/
    │   ├── main.py            # FastAPI: /health, /webhook/line, /liff/login, /api/auth/*
    │   ├── config.py          # อ่านค่าจาก environment / .env และตรวจค่าที่จำเป็น
    │   ├── security.py        # Argon2id, session token, ตรวจลายเซ็น LINE, token ยืนยันตัดสต็อก
    │   ├── db.py              # เชื่อมต่อ PostgreSQL ด้วย psycopg v3 (async pool)
    │   ├── line_client.py     # เรียก LINE Messaging API / ตรวจ LINE ID token
    │   ├── flex.py            # สร้างการ์ด Flex Message ภาษาไทย
    │   ├── parser.py          # แยกคำสั่งภาษาไทย/อังกฤษ
    │   └── static/liff-login.html
    ├── sql/
    │   ├── 001_schema.sql     # ตาราง, index, 5 คลังตั้งต้น, ฟังก์ชัน deduct_stock
    │   └── 002_seed_demo.sql  # ข้อมูลตัวอย่าง (ไม่มีรหัสผ่าน)
    ├── scripts/create_user.py # สร้างผู้ใช้พร้อม hash รหัสผ่าน
    ├── tests/test_core.py
    ├── .env.example
    ├── requirements.txt
    ├── requirements-dev.txt
    └── Dockerfile

## 1. ตั้งค่าฐานข้อมูล Supabase
1. สร้างโปรเจกต์ที่ https://supabase.com
2. เปิด **SQL Editor** แล้วรัน sql/001_schema.sql จากนั้นรัน sql/002_seed_demo.sql (ถ้าต้องการข้อมูลตัวอย่าง)
3. ไปที่ **Project Settings → Database → Connection string** คัดลอก URI มาใส่ DATABASE_URL
   (ใช้ Direct connection หรือ Session pooler ก็ได้ และใช้ Transaction pooler พอร์ต 6543 ได้เช่นกัน เพราะโค้ดปิด prepared statements ไว้)

## 2. ตั้งค่า LINE Developers
1. สร้าง Provider และ **Messaging API channel** (LINE OA) ที่ https://developers.line.biz
2. คัดลอก **Channel secret** → LINE_CHANNEL_SECRET และออก **Channel access token (long-lived)** → LINE_CHANNEL_ACCESS_TOKEN
3. ในแท็บ Messaging API: ปิด Auto-reply messages และเปิด **Use webhook**
4. สร้าง **LINE Login channel** (สำหรับ LIFF) ใน Provider เดียวกัน แล้วเพิ่ม **LIFF app**
   - Endpoint URL: https://<โดเมนของคุณ>/liff/login
   - Size: Full หรือ Tall, Scope: openid, profile (และ chat_message.write ถ้าต้องการให้หน้า LIFF ส่งข้อความเข้าแชท)
5. คัดลอก **LIFF ID** (เช่น 1234567890-AbCdEfGh) → LIFF_ID

## 3. รันในเครื่อง
    python3 -m venv .venv
    source .venv/bin/activate
    pip install -r requirements.txt
    cp .env.example .env
    # แก้ไขค่าใน .env ให้ครบ
    openssl rand -hex 32   # ใช้ค่านี้เป็น ACTION_SIGNING_SECRET

    uvicorn app.main:app --reload --port 8000

การทดสอบ LINE webhook จากเครื่องต้องมี HTTPS สาธารณะ เช่นใช้ cloudflared tunnel --url http://localhost:8000 หรือ ngrok http 8000
แล้วตั้ง Webhook URL เป็น https://<โดเมน>/webhook/line และกด **Verify**

## 4. สร้างผู้ใช้
    # สร้าง SQL ที่มีเฉพาะ hash (นำไปวางใน Supabase SQL Editor)
    python scripts/create_user.py --username admin --role admin --full-name "ผู้ดูแลระบบ"

    # หรือบันทึกลงฐานข้อมูลโดยตรง (ใช้ DATABASE_URL)
    python scripts/create_user.py --username admin --role admin --insert
    python scripts/create_user.py --username somchai --role warehouse --warehouses WH-01,WH-02 --insert

รหัสผ่านจะถูกถามแบบซ่อน ไม่ถูกเก็บเป็นข้อความธรรมดา

| role | สิทธิ์ |
| --- | --- |
| admin | เช็กสต็อก + ตัดสต็อกได้ทุกคลัง |
| warehouse | เช็กสต็อก + ตัดสต็อกเฉพาะคลังที่ได้รับสิทธิ์ใน user_warehouses |
| sales / viewer | เช็กสต็อกและดูรูปเท่านั้น |

## 5. เปลี่ยนชื่อ 5 คลังเป็นชื่อจริง
    UPDATE warehouses SET name = 'คลังบางนา',    location = 'กรุงเทพฯ' WHERE code = 'WH-01';
    UPDATE warehouses SET name = 'คลังรังสิต',    location = 'ปทุมธานี' WHERE code = 'WH-02';
    UPDATE warehouses SET name = 'คลังเชียงใหม่', location = 'เชียงใหม่' WHERE code = 'WH-03';
    UPDATE warehouses SET name = 'คลังขอนแก่น',  location = 'ขอนแก่น' WHERE code = 'WH-04';
    UPDATE warehouses SET name = 'คลังหาดใหญ่',  location = 'สงขลา' WHERE code = 'WH-05';

ควรคงรหัส WH-01..WH-05 ไว้ เพราะคำสั่ง คลัง1..คลัง5 อ้างอิงรหัสเหล่านี้

## 6. เพิ่มรูปสินค้า
อัปโหลดรูปไปที่ Supabase Storage (bucket แบบ public) แล้วบันทึก URL แบบ https:
    INSERT INTO product_images (product_id, image_url, thumbnail_url, alt_text, is_primary)
    SELECT id, 'https://<project>.supabase.co/storage/v1/object/public/products/SKU-101.jpg',
           'https://<project>.supabase.co/storage/v1/object/public/products/SKU-101-thumb.jpg', name, TRUE
    FROM products WHERE sku = 'SKU-101';

LINE แสดงเฉพาะรูป https ถ้าสินค้าไม่มีรูป การ์ดจะแสดงโดยไม่มีรูปแทน

## 7. คำสั่งในแชท LINE
| พิมพ์ | ผลลัพธ์ |
| --- | --- |
| ล็อกอิน | การ์ดพร้อมปุ่มเปิดหน้าเข้าสู่ระบบ |
| SKU-101 หรือ 8850000000101 | เช็กสต็อกตามรหัส SKU / บาร์โค้ด |
| น้ำดื่ม หรือ เช็ก กาแฟ | ค้นหาจากชื่อ/คำค้น ถ้าเจอหลายรายการจะแสดงรายการให้เลือก |
| ช่วยเหลือ / help | แสดงวิธีใช้ |
| ตัด SKU-101 คลัง2 5 | การ์ดยืนยันตัดสต็อก (admin / warehouse) |
| ตัดสต็อก SKU-101 WH-02 5 SO-1234 | เหมือนข้างบน พร้อมเลขอ้างอิง |
| out SKU-101 wh2 5 | เหมือนข้างบน |
| ออกจากระบบ / logout | ยกเลิก session และยกเลิกการผูกบัญชี LINE |

ขั้นตอนตัดสต็อก: พิมพ์คำสั่ง → บอทส่งการ์ดยืนยัน (ยังไม่ตัด) → กด **ยืนยันตัดสต็อก** → บอทส่งใบยืนยันพร้อมยอดคงเหลือ
การ์ดยืนยันหมดอายุใน 600 วินาที (ปรับด้วย ACTION_TOKEN_TTL_SECONDS) และกดยืนยันซ้ำจะไม่ตัดซ้ำ

## 8. Deploy
ใช้ Docker ได้ทุกที่ (Cloud Run, Render, Railway, Fly.io ฯลฯ):
    docker build -t line-stock-bot .
    docker run --env-file .env -p 8000:8000 line-stock-bot

หรือไม่ใช้ Docker: uvicorn app.main:app --host 0.0.0.0 --port $PORT
ตั้งค่า environment variables ทั้งหมดจาก .env.example บนแพลตฟอร์ม และใช้ HTTPS
จากนั้นตั้ง LIFF Endpoint URL และ Webhook URL เป็นโดเมนจริง

## 9. ทดสอบ
    pip install -r requirements-dev.txt
    pytest -q
    python -m compileall app scripts

## API
| Method | Path | ใช้ทำอะไร |
| --- | --- | --- |
| GET | /health | ตรวจสถานะเซิร์ฟเวอร์ |
| POST | /webhook/line | รับ event จาก LINE (ตรวจลายเซ็น) |
| GET | /liff/login | หน้าเข้าสู่ระบบ LIFF |
| GET | /api/config/public | คืนค่า liffId เท่านั้น |
| POST | /api/auth/login | {username, password, idToken?} |
| POST | /api/auth/logout | {sessionToken, unlinkLine} หรือ header Authorization: Bearer <token> |
