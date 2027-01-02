FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN mkdir -p app/static scripts sql && touch scripts/__init__.py
COPY __init__.py config.py db.py exports.py flex.py line_client.py main.py parser.py security.py storage.py ocr.py imports.py quotes.py promptpay.py permissions.py attendance.py sales_suite.py kpi.py branches.py ai_agent.py stock_breakdown.py esign.py secretary.py warehouse_admin.py quote_pdf.py chat_archive.py backup_system.py pos.py pos_render.py companies.py wholesale.py wholesale_pdf.py ./app/
COPY liff-login.html liff-scan.html admin-users.html admin-stock.html admin-products.html admin-audit.html admin-logistics.html public-track.html admin-ocr.html admin-guide.html admin-rma.html admin-stocktake.html admin-po.html admin-ar.html admin-quote.html public-quote.html admin-expenses.html liff-attendance.html admin-attendance.html liff-trip-plan.html admin-promotions.html admin-sales-push.html admin-kpi.html admin-sales-report.html admin-branches.html admin-ai.html public-sign.html admin-secretary.html admin-nav.js quote-draft.html admin-chat-archive.html admin-backup.html pos.html admin-pos.html admin-pos-settings.html public-tax-invoice.html admin-companies.html admin-wholesale.html admin-user-menus.html ./app/static/
RUN mkdir -p app/fonts
COPY Sarabun-Regular.ttf Sarabun-Bold.ttf Sarabun-OFL.txt ./app/fonts/
COPY create_user.py ./scripts/
COPY 001_schema.sql 002_seed_demo.sql ./sql/

RUN useradd --create-home --uid 10001 appuser && chown -R appuser /app
USER appuser

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
