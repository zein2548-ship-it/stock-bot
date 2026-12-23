-- =====================================================================
-- ข้อมูลตัวอย่างสำหรับทดสอบ (รันหลัง 001_schema.sql)
-- ไม่มีรหัสผ่านใด ๆ ในไฟล์นี้
-- สร้างผู้ใช้ด้วย:  python scripts/create_user.py --username admin --role admin
-- =====================================================================

INSERT INTO categories (id, name) VALUES
    (1, 'เครื่องดื่ม'),
    (2, 'ขนม'),
    (3, 'ของใช้ในบ้าน')
ON CONFLICT (id) DO NOTHING;
SELECT setval(pg_get_serial_sequence('categories', 'id'), GREATEST((SELECT MAX(id) FROM categories), 1));

INSERT INTO products (sku, barcode, name, brand, search_keywords, category_id, unit, sale_price, min_stock_level) VALUES
    ('SKU-101', '8850000000101', 'น้ำดื่ม 600 มล.',        'อควาเพียว', 'น้ำเปล่า น้ำดื่ม water bottle', 1, 'ขวด',  7.00,  50),
    ('SKU-102', '8850000000102', 'กาแฟกระป๋อง 180 มล.',    'คอฟฟี่พลัส', 'กาแฟ coffee canned',          1, 'กระป๋อง', 15.00, 24),
    ('SKU-201', '8850000000201', 'มันฝรั่งทอด รสดั้งเดิม', 'ครันชี่',    'ขนม มันฝรั่ง chips potato',    2, 'ถุง',  20.00, 30),
    ('SKU-301', '8850000000301', 'น้ำยาล้างจาน 500 มล.',   'คลีนโฮม',   'น้ำยาล้างจาน dishwashing',    3, 'ขวด',  39.00, 12)
ON CONFLICT (sku) DO NOTHING;

-- รูปตัวอย่าง (placeholder) - เปลี่ยนเป็น URL จริงจาก Supabase Storage ได้
INSERT INTO product_images (product_id, image_url, thumbnail_url, alt_text, is_primary, sort_order)
SELECT p.id, v.img, v.thumb, p.name, TRUE, 0
FROM (VALUES
    ('SKU-101', 'https://placehold.co/1024x1024/png?text=SKU-101', 'https://placehold.co/512x512/png?text=SKU-101'),
    ('SKU-102', 'https://placehold.co/1024x1024/png?text=SKU-102', 'https://placehold.co/512x512/png?text=SKU-102'),
    ('SKU-201', 'https://placehold.co/1024x1024/png?text=SKU-201', 'https://placehold.co/512x512/png?text=SKU-201')
) AS v(sku, img, thumb)
JOIN products p ON p.sku = v.sku
WHERE NOT EXISTS (SELECT 1 FROM product_images pi WHERE pi.product_id = p.id);
-- SKU-301 ตั้งใจไม่ใส่รูป เพื่อทดสอบกรณีไม่มีรูป

-- สต็อกตัวอย่างทั้ง 5 คลัง
INSERT INTO inventory (product_id, warehouse_id, on_hand_qty, reserved_qty, incoming_qty)
SELECT p.id, w.id, v.on_hand, v.reserved, v.incoming
FROM (VALUES
    ('SKU-101', 'WH-01', 120, 10, 0),
    ('SKU-101', 'WH-02',  80,  0, 50),
    ('SKU-101', 'WH-03',  45,  5, 0),
    ('SKU-101', 'WH-04',  30,  0, 0),
    ('SKU-101', 'WH-05',  15,  0, 24),
    ('SKU-102', 'WH-01',  60,  0, 0),
    ('SKU-102', 'WH-02',  20,  2, 0),
    ('SKU-102', 'WH-03',   0,  0, 48),
    ('SKU-201', 'WH-01',  90,  0, 0),
    ('SKU-201', 'WH-04',  12,  0, 0),
    ('SKU-301', 'WH-01',  25,  0, 0),
    ('SKU-301', 'WH-05',   8,  3, 0)
) AS v(sku, wh, on_hand, reserved, incoming)
JOIN products p   ON p.sku = v.sku
JOIN warehouses w ON w.code = v.wh
ON CONFLICT (product_id, warehouse_id) DO NOTHING;
