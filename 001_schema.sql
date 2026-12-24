-- =====================================================================
-- LINE OA Inventory Chatbot - Schema (PostgreSQL / Supabase)
-- รันไฟล์นี้ก่อนใน Supabase SQL Editor (หรือ psql)
-- =====================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- ---------------------------------------------------------------------
-- 1. หมวดหมู่สินค้า
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS categories (
    id          SERIAL PRIMARY KEY,
    name        VARCHAR(150) NOT NULL,
    parent_id   INT REFERENCES categories(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------
-- 2. สินค้า (Master SKU)
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS products (
    id               SERIAL PRIMARY KEY,
    sku              VARCHAR(64) NOT NULL UNIQUE,
    barcode          VARCHAR(64),
    name             VARCHAR(255) NOT NULL,
    brand            VARCHAR(120),
    search_keywords  TEXT DEFAULT '',
    category_id      INT REFERENCES categories(id) ON DELETE SET NULL,
    unit             VARCHAR(32) NOT NULL DEFAULT 'ชิ้น',
    sale_price       NUMERIC(12, 2) NOT NULL DEFAULT 0,
    min_stock_level  INT NOT NULL DEFAULT 0,
    is_active        BOOLEAN NOT NULL DEFAULT TRUE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_products_name_trgm     ON products USING gin (name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_products_keywords_trgm ON products USING gin (search_keywords gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_products_barcode       ON products (barcode);

-- ---------------------------------------------------------------------
-- 3. รูปภาพสินค้า (ไฟล์จริงเก็บบน Storage, ที่นี่เก็บเฉพาะ URL แบบ https)
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS product_images (
    id             SERIAL PRIMARY KEY,
    product_id     INT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    image_url      TEXT NOT NULL CHECK (image_url LIKE 'https://%'),
    thumbnail_url  TEXT CHECK (thumbnail_url IS NULL OR thumbnail_url LIKE 'https://%'),
    alt_text       VARCHAR(255),
    is_primary     BOOLEAN NOT NULL DEFAULT FALSE,
    sort_order     INT NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_product_images_product ON product_images (product_id, sort_order);

-- รูปหลักได้ไม่เกิน 1 รูปต่อสินค้า
CREATE UNIQUE INDEX IF NOT EXISTS idx_product_images_one_primary
    ON product_images (product_id) WHERE is_primary = TRUE;

-- ---------------------------------------------------------------------
-- 4. คลังสินค้า
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS warehouses (
    id          SERIAL PRIMARY KEY,
    code        VARCHAR(32) NOT NULL UNIQUE,
    name        VARCHAR(150) NOT NULL,
    location    TEXT,
    is_active   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------
-- 5. ผู้ใช้งาน + ระบบล็อกอิน
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    id             SERIAL PRIMARY KEY,
    username       VARCHAR(64) NOT NULL UNIQUE,
    email          VARCHAR(255) UNIQUE,
    password_hash  TEXT NOT NULL,   -- Argon2id เท่านั้น ห้ามเก็บรหัสผ่านจริง
    full_name      VARCHAR(150) NOT NULL,
    role           VARCHAR(20) NOT NULL DEFAULT 'viewer'
                   CHECK (role IN ('admin', 'warehouse', 'sales', 'viewer')),
    line_user_id   VARCHAR(64) UNIQUE,
    is_active      BOOLEAN NOT NULL DEFAULT TRUE,
    last_login_at  TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------
-- 6. สิทธิ์รายคลังของผู้ใช้
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_warehouses (
    user_id       INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    warehouse_id  INT NOT NULL REFERENCES warehouses(id) ON DELETE CASCADE,
    can_deduct    BOOLEAN NOT NULL DEFAULT TRUE,
    can_receive   BOOLEAN NOT NULL DEFAULT TRUE,
    can_transfer  BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (user_id, warehouse_id)
);

-- ---------------------------------------------------------------------
-- 7. Session การล็อกอิน (เก็บเฉพาะ SHA-256 ของ token)
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_sessions (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash   TEXT NOT NULL UNIQUE,
    platform     VARCHAR(20) NOT NULL DEFAULT 'line_liff'
                 CHECK (platform IN ('line_liff', 'web', 'api')),
    device_info  TEXT,
    expires_at   TIMESTAMPTZ NOT NULL,
    revoked_at   TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON user_sessions (user_id);

-- ---------------------------------------------------------------------
-- 8. ยอดสต็อกปัจจุบัน แยกตามสินค้าและคลัง
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS inventory (
    id             SERIAL PRIMARY KEY,
    product_id     INT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    warehouse_id   INT NOT NULL REFERENCES warehouses(id) ON DELETE CASCADE,
    on_hand_qty    INT NOT NULL DEFAULT 0 CHECK (on_hand_qty >= 0),
    reserved_qty   INT NOT NULL DEFAULT 0 CHECK (reserved_qty >= 0),
    incoming_qty   INT NOT NULL DEFAULT 0 CHECK (incoming_qty >= 0),
    available_qty  INT GENERATED ALWAYS AS (on_hand_qty - reserved_qty) STORED,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (product_id, warehouse_id)
);

-- ---------------------------------------------------------------------
-- 9. ประวัติความเคลื่อนไหวสต็อก (append-only)
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS stock_movements (
    id               BIGSERIAL PRIMARY KEY,
    product_id       INT NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
    warehouse_id     INT NOT NULL REFERENCES warehouses(id) ON DELETE RESTRICT,
    movement_type    VARCHAR(16) NOT NULL
                     CHECK (movement_type IN ('IN', 'OUT', 'RESERVE', 'RELEASE', 'ADJUST', 'TRANSFER')),
    qty_change       INT NOT NULL,
    ref_no           VARCHAR(64),
    note             TEXT,
    created_by       INT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    idempotency_key  VARCHAR(128) UNIQUE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_movements_product_time ON stock_movements (product_id, created_at DESC);

-- ---------------------------------------------------------------------
-- 10. รายการจองสินค้า
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reservations (
    id                   SERIAL PRIMARY KEY,
    product_id           INT NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
    warehouse_id         INT NOT NULL REFERENCES warehouses(id) ON DELETE RESTRICT,
    qty                  INT NOT NULL CHECK (qty > 0),
    customer_or_project  VARCHAR(255) NOT NULL,
    ref_no               VARCHAR(64),
    status               VARCHAR(16) NOT NULL DEFAULT 'ACTIVE'
                         CHECK (status IN ('ACTIVE', 'FULFILLED', 'CANCELLED', 'EXPIRED')),
    expires_at           TIMESTAMPTZ,
    created_by           INT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_reservations_product ON reservations (product_id, status);

-- ---------------------------------------------------------------------
-- 11. บันทึกคำถามในแชทบอท
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chatbot_logs (
    id                  BIGSERIAL PRIMARY KEY,
    user_id             INT REFERENCES users(id) ON DELETE SET NULL,
    line_user_id        VARCHAR(64),
    raw_query           TEXT NOT NULL,
    matched_product_id  INT REFERENCES products(id) ON DELETE SET NULL,
    response_type       VARCHAR(32),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_chatbot_logs_time ON chatbot_logs (created_at DESC);

-- ---------------------------------------------------------------------
-- ข้อมูลตั้งต้น: 5 คลังสินค้า (แก้ชื่อ/ที่ตั้งจริงได้ภายหลัง)
-- ---------------------------------------------------------------------
INSERT INTO warehouses (code, name, location) VALUES
    ('WH-01', 'คลัง 1 (หลัก)', 'แก้ไขที่ตั้งคลัง 1'),
    ('WH-02', 'คลัง 2',        'แก้ไขที่ตั้งคลัง 2'),
    ('WH-03', 'คลัง 3',        'แก้ไขที่ตั้งคลัง 3'),
    ('WH-04', 'คลัง 4',        'แก้ไขที่ตั้งคลัง 4'),
    ('WH-05', 'คลัง 5',        'แก้ไขที่ตั้งคลัง 5')
ON CONFLICT (code) DO NOTHING;

-- ---------------------------------------------------------------------
-- ฟังก์ชันตัดสต็อกแบบ Atomic
--   * กันตัดซ้ำด้วย idempotency_key (ถ้าเคยตัดด้วย key เดิม จะคืนผลเดิมและ already_done = TRUE)
--   * ตรวจผู้ใช้ยังใช้งานอยู่ และ role เป็น admin / warehouse
--   * ตรวจสิทธิ์รายคลังจาก user_warehouses (ยกเว้น admin)
--   * ล็อกแถว inventory ด้วย SELECT ... FOR UPDATE กันกดตัดพร้อมกัน
--   * ตรวจ available_qty >= จำนวนที่ตัด
--   * อัปเดต inventory + บันทึก stock_movements ใน transaction เดียวกัน
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION deduct_stock(
    p_user_id          INT,
    p_sku              VARCHAR,
    p_warehouse_code   VARCHAR,
    p_qty              INT,
    p_ref_no           VARCHAR DEFAULT NULL,
    p_note             TEXT DEFAULT NULL,
    p_idempotency_key  VARCHAR DEFAULT NULL
)
RETURNS TABLE (
    success          BOOLEAN,
    message          TEXT,
    on_hand_after    INT,
    available_after  INT,
    already_done     BOOLEAN
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_role         VARCHAR;
    v_product_id   INT;
    v_warehouse_id INT;
    v_can_deduct   BOOLEAN;
    v_on_hand      INT;
    v_reserved     INT;
    v_prev_qty     INT;
    v_prev_product INT;
    v_prev_wh      INT;
BEGIN
    IF p_qty IS NULL OR p_qty <= 0 THEN
        RETURN QUERY SELECT FALSE, 'จำนวนต้องมากกว่า 0'::TEXT, NULL::INT, NULL::INT, FALSE;
        RETURN;
    END IF;

    -- ตรวจผู้ใช้และสิทธิ์ (ทำก่อนคืนผลซ้ำ เพื่อไม่ให้คนไม่มีสิทธิ์เห็นผลของคนอื่น)
    SELECT role INTO v_role FROM users WHERE id = p_user_id AND is_active = TRUE;
    IF v_role IS NULL THEN
        RETURN QUERY SELECT FALSE, 'ไม่พบบัญชีผู้ใช้หรือบัญชีถูกระงับ'::TEXT, NULL::INT, NULL::INT, FALSE;
        RETURN;
    END IF;
    IF v_role NOT IN ('admin', 'warehouse', 'sales') THEN
        RETURN QUERY SELECT FALSE, 'บัญชีนี้ไม่มีสิทธิ์ตัดสต็อก'::TEXT, NULL::INT, NULL::INT, FALSE;
        RETURN;
    END IF;

    SELECT id INTO v_product_id FROM products
    WHERE upper(sku) = upper(trim(p_sku)) AND is_active = TRUE;
    IF v_product_id IS NULL THEN
        RETURN QUERY SELECT FALSE, ('ไม่พบรหัสสินค้า ' || p_sku)::TEXT, NULL::INT, NULL::INT, FALSE;
        RETURN;
    END IF;

    SELECT id INTO v_warehouse_id FROM warehouses
    WHERE upper(code) = upper(trim(p_warehouse_code)) AND is_active = TRUE;
    IF v_warehouse_id IS NULL THEN
        RETURN QUERY SELECT FALSE, ('ไม่พบรหัสคลัง ' || p_warehouse_code)::TEXT, NULL::INT, NULL::INT, FALSE;
        RETURN;
    END IF;

    IF v_role <> 'admin' THEN
        SELECT can_deduct INTO v_can_deduct
        FROM user_warehouses
        WHERE user_id = p_user_id AND warehouse_id = v_warehouse_id;

        IF COALESCE(v_can_deduct, FALSE) = FALSE THEN
            RETURN QUERY SELECT FALSE, ('คุณไม่มีสิทธิ์ตัดสต็อกคลัง ' || p_warehouse_code)::TEXT,
                         NULL::INT, NULL::INT, FALSE;
            RETURN;
        END IF;
    END IF;

    -- ล็อกแถวสต็อก (ถ้ามีคำขอที่ใช้ key เดียวกันพร้อมกัน คำขอที่สองจะรอตรงนี้)
    SELECT on_hand_qty, reserved_qty
    INTO v_on_hand, v_reserved
    FROM inventory
    WHERE product_id = v_product_id AND warehouse_id = v_warehouse_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN QUERY SELECT FALSE, ('ยังไม่มีรายการสต็อกสินค้านี้ในคลัง ' || p_warehouse_code)::TEXT,
                     NULL::INT, NULL::INT, FALSE;
        RETURN;
    END IF;

    -- กันตัดซ้ำ: ตรวจหลังได้ล็อกแล้ว เพื่อให้เห็นรายการของคำขอที่เพิ่ง commit
    IF p_idempotency_key IS NOT NULL THEN
        SELECT -qty_change, product_id, warehouse_id
        INTO v_prev_qty, v_prev_product, v_prev_wh
        FROM stock_movements WHERE idempotency_key = p_idempotency_key;

        IF FOUND THEN
            IF v_prev_product = v_product_id AND v_prev_wh = v_warehouse_id THEN
                RETURN QUERY SELECT TRUE, 'รายการนี้ถูกตัดสต็อกไปแล้วก่อนหน้านี้'::TEXT,
                             v_on_hand, (v_on_hand - v_reserved), TRUE;
            ELSE
                RETURN QUERY SELECT FALSE, 'รหัสกันซ้ำนี้ถูกใช้กับรายการอื่นแล้ว'::TEXT,
                             NULL::INT, NULL::INT, TRUE;
            END IF;
            RETURN;
        END IF;
    END IF;

    IF (v_on_hand - v_reserved) < p_qty THEN
        RETURN QUERY SELECT FALSE,
            ('สต็อกพร้อมขายไม่พอ (เหลือ ' || (v_on_hand - v_reserved) || ')')::TEXT,
            v_on_hand, (v_on_hand - v_reserved), FALSE;
        RETURN;
    END IF;

    UPDATE inventory
    SET on_hand_qty = on_hand_qty - p_qty,
        updated_at  = NOW()
    WHERE product_id = v_product_id AND warehouse_id = v_warehouse_id;

    INSERT INTO stock_movements (
        product_id, warehouse_id, movement_type, qty_change,
        ref_no, note, created_by, idempotency_key
    ) VALUES (
        v_product_id, v_warehouse_id, 'OUT', -p_qty,
        p_ref_no, p_note, p_user_id, p_idempotency_key
    );

    RETURN QUERY SELECT
        TRUE,
        'ตัดสต็อกเรียบร้อย'::TEXT,
        v_on_hand - p_qty,
        (v_on_hand - p_qty) - v_reserved,
        FALSE;
EXCEPTION
    WHEN unique_violation THEN
        -- กันกรณีชนกันจาก idempotency_key (ทั้ง transaction ของคำสั่งนี้ถูกย้อนกลับ)
        RETURN QUERY SELECT FALSE, 'รายการนี้กำลังถูกประมวลผลหรือถูกตัดไปแล้ว'::TEXT,
                     NULL::INT, NULL::INT, TRUE;
END;
$$;

-- ความปลอดภัย: ห้าม anon / authenticated ของ Supabase เรียกฟังก์ชันนี้ตรง ๆ
-- (backend เชื่อมต่อด้วย role เจ้าของฐานข้อมูล / service เท่านั้น)
REVOKE ALL ON FUNCTION deduct_stock(INT, VARCHAR, VARCHAR, INT, VARCHAR, TEXT, VARCHAR) FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON FUNCTION deduct_stock(INT, VARCHAR, VARCHAR, INT, VARCHAR, TEXT, VARCHAR) FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON FUNCTION deduct_stock(INT, VARCHAR, VARCHAR, INT, VARCHAR, TEXT, VARCHAR) FROM authenticated;
    END IF;
END $$;
